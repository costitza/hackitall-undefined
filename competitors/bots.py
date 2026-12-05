#!/usr/bin/env python3
"""Seven distinct, non-naive competitor bot ideologies for realistic tournament simulation."""

from __future__ import annotations

import math

from base_bot import BaseCompetitorStrategy


class _TradingMixin:
    """Shared helper routines used selectively by the 7 distinct strategies."""

    def _refresh_suppliers(self):
        try:
            self.world.suppliers = self.api.get_suppliers()
        except Exception:
            pass

    def _ticks_left(self) -> int:
        return max(0, self.world.playing_ticks - self.world.tick)

    def _liquidate_price(self, st: dict, base_price: int) -> int:
        """On final 10 ticks, stop selling below min supplier price."""
        if self._ticks_left() <= 10 and base_price < self.world.lowest_supplier_price:
            return int(math.ceil(self.world.reservation_price))
        return base_price


class WarrenBot(_TradingMixin, BaseCompetitorStrategy):
    """
    1. The Value Investor:
       - ROIC-focused auction: avoids 80k bidding wars, discounts crowded (>3 stores) zones,
         targets 2 solid mid-tier stores at 18k-32k to keep 55-70k working capital.
       - Long stable contracts, high inventory buffer, steady pricing targeting rating 4.8-5.0.
    """

    name = "warren"

    def auction_max_bid(self, auc, sid, slots_left, unowned_count, elapsed_frac):
        if sid is None:
            return 18_000
        flow = self.world.estimate_store_flow(sid)
        zones = self.world.store_zones(sid)
        max_crowding = max((len(z.get("storeIds", [])) for z in zones), default=2)
        price_war_discount = 0.65 if max_crowding > 3 else 1.0
        est_margin = max(2.0, (self.world.reservation_price - self.world.wholesale_avg) * 0.28)
        roic_cap = int(flow * est_margin * 16.0 * price_war_discount)
        return min(32_000, max(12_000, roic_cap))

    def on_playing_tick(self):
        owned = self.world.my_stores()
        if not owned:
            return
        self._refresh_suppliers()
        ticks_left = self._ticks_left()
        max_dur = min(ticks_left, self.world.max_contract_duration())

        for st in owned:
            sid = st["id"]
            inv = int(st.get("inventory", 0))
            shelf = int(st.get("shelfCapacity", 300))
            rating = float(st.get("rating", 3.0))

            # Steady value pricing: slightly below midpoint when rating < 4.8, midpoint when >= 4.8
            p_mid = (self.world.reservation_price + self.world.lowest_supplier_price * 1.05) * 0.5
            target_p = int(round(p_mid * (0.90 if rating < 4.8 else 0.98)))
            target_p = self._liquidate_price(st, target_p)
            self._set_store_price(st, target_p)

            if ticks_left >= 3:
                dem = self._estimate_willing_demand(st, target_p)
                pipe = self._pipeline_qty(sid)
                target_rate = min(shelf, int(math.ceil(dem * 1.25)))
                need = max(0, target_rate - pipe)
                if inv < shelf * 0.35 and need > 0 and max_dur >= 2:
                    dur = min(max_dur, 25 if self.world.balance > 40_000 else 12)
                    bump = 1 if self.world.tick <= 1 else 0
                    self._order_from_cheapest(sid, min(need, shelf - inv), dur, bump=bump)


class BlitzBot(_TradingMixin, BaseCompetitorStrategy):
    """
    2. The Predatory Discounter:
       - Targets high-shelfCapacity stores (>=400) for volume.
       - Over-supplies early (+2/+3 bump) and dumps at cost + 2..4 for first 90 ticks
         to crush rival ratings and capture market share, then monetizes.
    """

    name = "blitz"

    def auction_max_bid(self, auc, sid, slots_left, unowned_count, elapsed_frac):
        shelf = int(auc.get("shelfCapacity") or self.world.stores.get(sid or -1, {}).get("shelfCapacity", 300))
        if shelf < 380 and elapsed_frac < 0.50:
            return 0
        flow = self.world.estimate_store_flow(sid) if sid else shelf * 0.6
        return min(68_000, max(15_000, int(flow * 160)))

    def on_playing_tick(self):
        owned = self.world.my_stores()
        if not owned:
            return
        self._refresh_suppliers()
        ticks_left = self._ticks_left()
        max_dur = min(ticks_left, self.world.max_contract_duration())

        for st in owned:
            sid = st["id"]
            inv = int(st.get("inventory", 0))
            shelf = int(st.get("shelfCapacity", 300))
            rating = float(st.get("rating", 3.0))

            # Predatory dumping phase for first 90 ticks (until rating >= 4.5)
            if self.world.tick < 90 and rating < 4.5:
                target_p = int(math.ceil(self.world.lowest_supplier_price)) + 3
            else:
                # Monetize captured customer base
                target_p = int(round(self.world.reservation_price * 0.56))
            target_p = self._liquidate_price(st, target_p)
            self._set_store_price(st, target_p)

            if ticks_left >= 3:
                dem = self._estimate_willing_demand(st, target_p)
                pipe = self._pipeline_qty(sid)
                need = max(0, min(shelf - inv, int(math.ceil(dem * 1.20)) - pipe))
                if need >= 4 and max_dur >= 2:
                    dur = min(max_dur, 15)
                    bump = 2 if self.world.tick <= 15 else 1
                    self._order_from_cheapest(sid, need, dur, bump=bump)


class CartelBot(_TradingMixin, BaseCompetitorStrategy):
    """
    3. The Supply Cartel / Bottleneck Corner:
       - Buys 1-2 cheap/mid stores (keeps 60-75k cash).
       - At Tick 0-1, locks cheapest suppliers for max duration (50 ticks) with +2/+3 bump
         using available cash to corner cheap supply, then sells at high margin.
    """

    name = "cartel"

    def auction_max_bid(self, auc, sid, slots_left, unowned_count, elapsed_frac):
        # Preserve 65k working capital for Tick 0 supplier cornering
        budget = max(0, self.world.balance - 65_000)
        if budget < 5_000 and unowned_count > 6:
            return 0
        flow = self.world.estimate_store_flow(sid) if sid else 200.0
        return min(budget, max(4_000, int(flow * 75)))

    def on_playing_tick(self):
        owned = self.world.my_stores()
        if not owned:
            return
        self._refresh_suppliers()
        ticks_left = self._ticks_left()
        max_dur = min(ticks_left, self.world.max_contract_duration())

        for st in owned:
            sid = st["id"]
            inv = int(st.get("inventory", 0))
            shelf = int(st.get("shelfCapacity", 300))

            # High margin pricing thanks to cornered cheap wholesale cost
            target_p = int(round((self.world.reservation_price + self.world.lowest_supplier_price) * 0.54))
            target_p = self._liquidate_price(st, target_p)
            self._set_store_price(st, target_p)

            if ticks_left >= 3 and max_dur >= 2:
                pipe = self._pipeline_qty(sid)
                dem = self._estimate_willing_demand(st, target_p)
                target_rate = min(shelf, max(int(math.ceil(dem * 1.15)), int(shelf * 0.6)))
                need = max(0, target_rate - pipe)
                if need >= 4 and inv < shelf * 0.85:
                    # Corner cheapest suppliers with max duration and +2/+3 priority bump
                    bump = 3 if self.world.tick <= 2 else 2
                    self._order_from_cheapest(sid, min(need, shelf - inv), max_dur, bump=bump)


class SharkBot(_TradingMixin, BaseCompetitorStrategy):
    """
    4. The Opportunist Sniping Shark:
       - Stays passive for the first 30% of auction rounds while aggressive bots burn 80k.
       - Dominates the middle/second half with 50-65k cash to grab 2 solid stores at 25-35k each.
       - Margin-maximizing pricing + strict end-game liquidation.
    """

    name = "shark"

    def auction_max_bid(self, auc, sid, slots_left, unowned_count, elapsed_frac):
        if elapsed_frac < 0.28:
            return 0
        flow = self.world.estimate_store_flow(sid) if sid else 250.0
        cap = min(38_000, max(12_000, int(flow * 130)))
        # Reserve enough for 2nd store if slots_left == 2
        if slots_left == 2:
            cap = min(cap, int(self.world.balance * 0.48))
        else:
            cap = min(cap, max(0, self.world.balance - 15_000))
        return cap

    def on_playing_tick(self):
        owned = self.world.my_stores()
        if not owned:
            return
        self._refresh_suppliers()
        ticks_left = self._ticks_left()
        max_dur = min(ticks_left, self.world.max_contract_duration())

        for st in owned:
            sid = st["id"]
            inv = int(st.get("inventory", 0))
            shelf = int(st.get("shelfCapacity", 300))

            # If neighbors are empty, raise price; otherwise stay competitive on margin
            zones = self.world.store_zones(sid)
            rivals_empty = sum(
                1 for z in zones for s_id in z.get("storeIds", [])
                if s_id != sid and s_id in self.world.empty_stores
            )
            base_p = (self.world.reservation_price + self.world.lowest_supplier_price * 1.1) * 0.5
            target_p = int(round(base_p * (1.15 if rivals_empty > 0 else 0.96)))
            if ticks_left <= 15 and inv > 0:
                # Strict liquidation in final 15 ticks
                target_p = max(int(math.ceil(self.world.lowest_supplier_price)) + 1, int(round(self.world.reservation_price * 0.42)))
            target_p = self._liquidate_price(st, target_p)
            self._set_store_price(st, target_p)

            if ticks_left >= 3 and max_dur >= 2:
                dem = self._estimate_willing_demand(st, target_p)
                pipe = self._pipeline_qty(sid)
                need = max(0, min(shelf - inv, int(math.ceil(dem * 1.15)) - pipe))
                if need >= 4:
                    dur = min(max_dur, 18 if self.world.balance > 30_000 else 8)
                    self._order_from_cheapest(sid, need, dur, bump=(2 if self.world.tick <= 1 else 0))


class SubsidizerBot(_TradingMixin, BaseCompetitorStrategy):
    """
    7. The Multi-Zone Cross-Subsidizer:
       - Hunts exclusively 2-3 zone border stores.
       - Exploits volume-weighted localPriceDelta: uses high-margin / monopoly zone volume
         to amortize rating penalties from competitive adjacent zones.
    """

    name = "subsidizer"

    def auction_max_bid(self, auc, sid, slots_left, unowned_count, elapsed_frac):
        zones = self.world.store_zones(sid) if sid else []
        n_zones = len(zones) or len(auc.get("zoneNames") or [])
        if n_zones < 2 and elapsed_frac < 0.65:
            return 0
        flow = self.world.estimate_store_flow(sid) if sid else 300.0
        bonus = 1.35 if n_zones >= 3 else (1.15 if n_zones == 2 else 0.6)
        return min(76_000, max(10_000, int(flow * 150 * bonus)))

    def on_playing_tick(self):
        owned = self.world.my_stores()
        if not owned:
            return
        self._refresh_suppliers()
        ticks_left = self._ticks_left()
        max_dur = min(ticks_left, self.world.max_contract_duration())

        for st in owned:
            sid = st["id"]
            inv = int(st.get("inventory", 0))
            shelf = int(st.get("shelfCapacity", 300))
            zones = self.world.store_zones(sid)

            # Check if any served zone is a monopoly or low-competition cash cow
            monopoly_pop = sum(z["population"] for z in zones if len(z.get("storeIds", [])) <= 1)
            total_pop = max(1, sum(z["population"] for z in zones))
            mono_share = monopoly_pop / total_pop

            base_p = (self.world.reservation_price + self.world.lowest_supplier_price * 1.1) * 0.5
            # Higher monopoly share -> push price higher (localPriceDelta == 0 in monopoly zone!)
            target_p = int(round(base_p * (1.0 + 0.35 * mono_share)))
            target_p = self._liquidate_price(st, target_p)
            self._set_store_price(st, target_p)

            if ticks_left >= 3 and max_dur >= 2:
                dem = self._estimate_willing_demand(st, target_p)
                pipe = self._pipeline_qty(sid)
                need = max(0, min(shelf - inv, int(math.ceil(dem * 1.20)) - pipe))
                if need >= 4:
                    dur = min(max_dur, 20 if self.world.balance > 30_000 else 10)
                    self._order_from_cheapest(sid, need, dur, bump=(2 if self.world.tick <= 1 else 1))


class SurferBot(_TradingMixin, BaseCompetitorStrategy):
    """
    8. The Expiry-Wave Surfer:
       - Avoids Tick 1 crowding with short 10-15 tick contracts initially.
       - Right before each 50-tick expiry wave (ticks k*max_dur - 3 .. k*max_dur),
         pre-places max-duration (50-tick) contracts with +1 bump to capture freed capacity.
    """

    name = "surfer"

    def auction_max_bid(self, auc, sid, slots_left, unowned_count, elapsed_frac):
        flow = self.world.estimate_store_flow(sid) if sid else 250.0
        return min(58_000, max(12_000, int(flow * 135)))

    def on_playing_tick(self):
        owned = self.world.my_stores()
        if not owned:
            return
        self._refresh_suppliers()
        ticks_left = self._ticks_left()
        max_dur = max(2, self.world.max_contract_duration())
        wave_phase = self.world.tick % max(5, max_dur)
        in_expiry_wave = wave_phase >= max(1, max_dur - 4) or (self.world.tick >= max_dur - 4 and wave_phase <= 2)

        for st in owned:
            sid = st["id"]
            inv = int(st.get("inventory", 0))
            shelf = int(st.get("shelfCapacity", 300))

            p_mid = (self.world.reservation_price + self.world.lowest_supplier_price * 1.1) * 0.5
            target_p = int(round(p_mid * 0.95))
            target_p = self._liquidate_price(st, target_p)
            self._set_store_price(st, target_p)

            if ticks_left >= 3:
                dem = self._estimate_willing_demand(st, target_p)
                pipe = self._pipeline_qty(sid)
                need = max(0, min(shelf - inv, int(math.ceil(dem * 1.18)) - pipe))
                if need >= 4:
                    if in_expiry_wave:
                        dur = min(ticks_left, max_dur)
                        bump = 1
                    else:
                        dur = min(ticks_left, max(2, min(14, max_dur // 3)))
                        bump = 1 if self.world.tick <= 1 else 0
                    self._order_from_cheapest(sid, need, dur, bump=bump)


class VultureBot(_TradingMixin, BaseCompetitorStrategy):
    """
    9. The Stockout Vulture:
       - Keeps a 30-40% shelf buffer (pricing slightly above avg in normal ticks).
       - Monitors zone-stats for neighboring stores hitting delta == -0.04 or rating < 1.8;
         spikes price toward 0.85 * R to extract maximum margin when rivals run out of stock.
    """

    name = "vulture"

    def auction_max_bid(self, auc, sid, slots_left, unowned_count, elapsed_frac):
        flow = self.world.estimate_store_flow(sid) if sid else 250.0
        return min(62_000, max(14_000, int(flow * 140)))

    def on_playing_tick(self):
        owned = self.world.my_stores()
        if not owned:
            return
        self._refresh_suppliers()
        ticks_left = self._ticks_left()
        max_dur = min(ticks_left, self.world.max_contract_duration())

        for st in owned:
            sid = st["id"]
            inv = int(st.get("inventory", 0))
            shelf = int(st.get("shelfCapacity", 300))
            zones = self.world.store_zones(sid)

            # Detect empty or collapsing neighbors from public zone-stats
            empty_or_weak_rivals = 0
            total_rivals = 0
            for z in zones:
                for r_sid in z.get("storeIds", []):
                    if r_sid == sid:
                        continue
                    r_st = self.world.stores.get(r_sid, {})
                    if not r_st.get("owner"):
                        continue
                    total_rivals += 1
                    if r_sid in self.world.empty_stores or float(r_st.get("rating", 3.0)) < 1.8:
                        empty_or_weak_rivals += 1

            p_mid = (self.world.reservation_price + self.world.lowest_supplier_price * 1.1) * 0.5
            if total_rivals > 0 and empty_or_weak_rivals >= max(1, total_rivals // 2):
                # Vulture strike: spike price toward 0.85 * R while rivals have empty shelves!
                target_p = int(round(self.world.reservation_price * 0.82))
            else:
                # Normal tick: preserve 30-40% shelf buffer by pricing slightly above midpoint
                target_p = int(round(p_mid * 1.06))

            target_p = self._liquidate_price(st, target_p)
            self._set_store_price(st, target_p)

            if ticks_left >= 3 and max_dur >= 2:
                dem = self._estimate_willing_demand(st, p_mid)
                pipe = self._pipeline_qty(sid)
                target_stock = int(shelf * 0.40)
                buffer_topup = max(0, target_stock - inv) // 4
                need = max(0, min(shelf - inv, int(math.ceil(dem * 1.15)) + buffer_topup - pipe))
                if need >= 4:
                    dur = min(max_dur, 18 if self.world.balance > 30_000 else 8)
                    self._order_from_cheapest(sid, need, dur, bump=(2 if self.world.tick <= 1 else 0))


BOT_REGISTRY = {
    "warren": WarrenBot,
    "blitz": BlitzBot,
    "cartel": CartelBot,
    "shark": SharkBot,
    "subsidizer": SubsidizerBot,
    "surfer": SurferBot,
    "vulture": VultureBot,
}
