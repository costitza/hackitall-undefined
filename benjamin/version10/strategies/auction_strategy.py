import logging
import math
import random
import time

from api_client import GameAPI
from world_state import WorldState

log = logging.getLogger("AuctionStrategy")


def measure_rtt_p90_ms(api: GameAPI, samples_count: int = 5) -> float:
    """Measure 90th-percentile REST round-trip latency (ms)."""
    samples = []
    for _ in range(samples_count):
        t0 = time.perf_counter()
        try:
            api.get_game_state()
            samples.append((time.perf_counter() - t0) * 1000.0)
        except Exception:
            pass
    if not samples:
        return 35.0
    samples.sort()
    idx = min(len(samples) - 1, max(0, int(math.ceil(0.9 * len(samples))) - 1))
    return samples[idx]


def compute_npv_caps(
    stores: dict,
    zones: dict,
    wholesale_avg: float,
    reservation_price: float,
    balance: int,
    playing_ticks: int = 500,
    demand_per_customer: float = 1.5,
    owned_store_ids: set[int] | None = None,
    cap_mult: float = 1.0,
) -> tuple[dict[int, int], dict[int, float]]:
    """
    Compute per-store absolute NPV over `playing_ticks` and auction bid caps:
      - Potential customers per zone / len(storeIds) with cannibalization discount
      - Capped at shelfCapacity
      - Multiplied by estimated unit margin * playing_ticks
      - Top 10% allowed up to 82,000 (keeping 18,000 working capital)
    """
    owned_ids = owned_store_ids or set()

    # Count how many stores we already own/lead in each zone for cannibalization
    owned_in_zone: dict[int, int] = {}
    for zid, z in zones.items():
        sids = z.get("storeIds", [])
        cnt = sum(1 for s in sids if s in owned_ids)
        if cnt > 0:
            owned_in_zone[zid] = cnt

    zone_by_name = {z.get("name"): z for z in zones.values() if z.get("name")}
    avg_members = max(2.5, len(stores) / max(1, len(zones)))

    # Conservative competitive unit margin (approx 30% of max spread R - wholesale)
    est_unit_margin = max(2.0, (reservation_price - wholesale_avg) * 0.30)

    flows: dict[int, float] = {}
    npvs: dict[int, float] = {}

    for sid, st in stores.items():
        raw_demand = 0.0
        for zid, z in zones.items():
            store_ids = z.get("storeIds", [])
            if sid in store_ids and store_ids:
                base_share = (float(z.get("population", 0)) * demand_per_customer) / max(1.0, len(store_ids))
                k_owned = owned_in_zone.get(zid, 0)
                if k_owned > 0 and sid not in owned_ids:
                    # Cannibalization: discount customers we would steal from our own store(s)
                    cannibal_factor = 0.55 if k_owned == 1 else 0.35
                    base_share *= cannibal_factor
                raw_demand += base_share

        if raw_demand <= 0 and st.get("zoneNames"):
            for zn in st["zoneNames"]:
                z = zone_by_name.get(zn)
                if z:
                    n_m = len(z.get("storeIds", [])) or avg_members
                    base_share = (float(z.get("population", 0)) * demand_per_customer) / max(1.0, n_m)
                    k_owned = owned_in_zone.get(z.get("id"), 0)
                    if k_owned > 0 and sid not in owned_ids:
                        base_share *= 0.55 if k_owned == 1 else 0.35
                    raw_demand += base_share

        shelf_cap = float(st.get("shelfCapacity", 200))
        if raw_demand <= 0:
            raw_demand = shelf_cap * 0.5

        eff_flow = min(shelf_cap, raw_demand)
        flows[sid] = eff_flow
        # Discounted NPV (factor 0.25 accounts for fulfillment ramp-up, competition, and supply costs)
        npvs[sid] = eff_flow * est_unit_margin * max(50, playing_ticks) * 0.04

    sorted_npvs = sorted(npvs.values(), reverse=True)
    top_10_idx = min(len(sorted_npvs) - 1, max(0, int(len(sorted_npvs) * 0.10) - 1)) if sorted_npvs else 0
    top_10_npv = sorted_npvs[top_10_idx] if sorted_npvs else 1.0
    max_npv = sorted_npvs[0] if sorted_npvs else 1.0

    # Reserve 18,000 working capital for top hubs (allows bids up to 82,000 on 100k start)
    working_capital = min(18_000, int(balance * 0.20)) if balance >= 30_000 else int(balance * 0.25)
    max_auction_budget = max(0, balance - working_capital)
    top_cap_ceiling = min(max_auction_budget, int(82_000 * cap_mult))

    caps: dict[int, int] = {}
    for sid, npv in npvs.items():
        if max_npv <= 0:
            caps[sid] = 2_000
            continue
        rel = npv / max(1.0, top_10_npv)
        if npv >= top_10_npv:
            raw_cap = int(top_cap_ceiling * min(1.0, 0.85 + 0.15 * (npv / max(1.0, max_npv))))
        else:
            raw_cap = int(top_cap_ceiling * (rel ** 1.15) * 0.85)
        caps[sid] = max(1_000, min(top_cap_ceiling, int(round(min(raw_cap, npv)))))

    return caps, npvs


class AuctionStrategy:
    """
    Version 8 Hybrid Auction Strategy:
      - Absolute NPV valuation (shelfCapacity cap + zone cannibalization + dynamic playingTicks)
      - Up to 82,000 cap for top 10% hubs (reserving 18,000 working capital)
      - Rival cash cap: never bid above max_rival_cash + 1
      - 2-store Hub + Anchor strategy (Slot 1: top 15-20% -> 35% after 40%; Slot 2: cheap 500-4000 filler)
      - Anti-DNQ emergency mode when <= 6 rounds remain and 0 stores owned
      - Clock-skew-adjusted snipe at 95ms + RTT_p90 (+-15ms jitter)
    """

    def __init__(self, api: GameAPI, world: WorldState):
        self.api = api
        self.world = world
        self.last_bid_ts = 0.0
        self._start_cash = 0
        self._rtt_p90_ms: float | None = None
        self._probed_rounds: set[int] = set()
        self._total_auction_rounds_est: int = 0
        self._rng = random.Random()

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

    def decide_and_act(self):
        if self.world.balance > self._start_cash:
            self._start_cash = self.world.balance

        if not self.world.open_auctions:
            return

        if self._rtt_p90_ms is None:
            self._rtt_p90_ms = min(250.0, max(5.0, measure_rtt_p90_ms(self.api)))
            log.info(f"Measured RTT_p90={self._rtt_p90_ms:.1f} ms | clock_offset={self.world.clock_offset_ms:.1f} ms")

        owned = self.world.my_stores()
        owned_ids = {st["id"] for st in owned}
        leading_ids = set()
        leading_open = 0
        for a in self.world.open_auctions.values():
            if a.get("currentLeader") == self.world.team_name:
                leading_open += 1
                sid_l = self._resolve_store_id(a)
                if sid_l:
                    leading_ids.add(sid_l)

        max_stores = int(self.world.auction_settings.get("maxStoresPerTeam", 2) or 2)
        slots_left = max_stores - len(owned) - leading_open
        if slots_left <= 0:
            return

        cooldown = self.world.auction_settings.get("bidCooldownMs", 500) / 1000.0
        if time.time() - self.last_bid_ts < cooldown + 0.03:
            return

        committed = sum(
            int(a.get("currentHighBid", 0))
            for a in self.world.open_auctions.values()
            if a.get("currentLeader") == self.world.team_name
        )

        unowned_stores = [st for st in self.world.stores.values() if not st.get("owner")]
        unowned_count = len(unowned_stores)
        total_stores = max(len(self.world.stores), unowned_count, 1)
        if self._total_auction_rounds_est == 0:
            self._total_auction_rounds_est = total_stores
        rounds_elapsed_frac = 1.0 - (unowned_count / max(1, self._total_auction_rounds_est))

        start_cash = self._start_cash or self.world.balance or 100_000
        est_playing_ticks = self.world.playing_ticks if self.world.playing_ticks >= 100 else 500

        npv_caps, _ = compute_npv_caps(
            stores=self.world.stores,
            zones=self.world.zones,
            wholesale_avg=self.world.wholesale_avg,
            reservation_price=self.world.reservation_price,
            balance=start_cash,
            playing_ticks=est_playing_ticks,
            demand_per_customer=self.world.demand_per_customer,
            owned_store_ids=owned_ids | leading_ids,
            cap_mult=self.world.auction_cap_mult,
        )

        # Working capital reserve: 18,000 for Slot 1, or ~8,000 once we already own 1 store
        have_one = (len(owned) + leading_open) >= 1
        reserve_cash = 8_000 if have_one else min(18_000, int(start_cash * 0.20))
        cash_avail = self.world.balance - committed - reserve_cash
        if cash_avail <= 0:
            return

        # Rival cash cap: never bid more than max_rival_balance + 1
        max_rival_cash = self.world.max_rival_cash_with_slots(max_stores)

        now_ms = self.world.server_now_ms()
        round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)
        snipe_trigger_ms = 125.0 + self._rtt_p90_ms + self._rng.uniform(-15.0, 15.0)
        snipe_trigger_ms = max(60.0, snipe_trigger_ms)

        rem_caps = sorted((npv_caps.get(st.get("id"), 0) for st in unowned_stores), reverse=True)
        # Slot 1 filter: Top 20% initially; relax progressively so we never miss the Hub window
        if rounds_elapsed_frac < 0.35:
            slot1_frac = 0.20
        elif rounds_elapsed_frac < 0.60:
            slot1_frac = 0.40
        else:
            slot1_frac = 0.75
        slot1_cut = 0
        if rem_caps and not have_one:
            k_idx = min(len(rem_caps) - 1, max(0, int(len(rem_caps) * slot1_frac) - 1))
            slot1_cut = rem_caps[k_idx]

        # Anti-DNQ: <= 8 rounds remaining and 0 stores owned
        anti_dnq = (len(owned) + leading_open == 0) and (unowned_count <= 8)

        candidates = sorted(
            self.world.open_auctions.values(),
            key=lambda a: (int(a.get("endsAtEpochMs") or 0), -npv_caps.get(self._resolve_store_id(a), 0)),
        )

        for auc in candidates:
            if auc.get("currentLeader") == self.world.team_name:
                continue

            rid = auc["roundId"]
            sid_auc = self._resolve_store_id(auc)
            if sid_auc and sid_auc in self.world.stores and auc.get("zoneNames"):
                if not self.world.stores[sid_auc].get("zoneNames"):
                    self.world.stores[sid_auc]["zoneNames"] = list(auc["zoneNames"])

            ends_ms = int(auc.get("endsAtEpochMs") or 0)
            ms_rem = (ends_ms - now_ms) if ends_ms > 0 else 9999
            if ends_ms > 0 and round_dur_s > 2:
                window = min(3500, (round_dur_s * 1000) // 2) if round_dur_s > 4 else 1850
                if ms_rem > window or ms_rem < max(20.0, self._rtt_p90_ms + 10.0):
                    continue
                if ms_rem > snipe_trigger_ms and rid in self._probed_rounds:
                    continue

            store_cap = npv_caps.get(sid_auc, 10_000)
            high = int(auc.get("currentHighBid", 0))
            if auc.get("currentLeader") and auc.get("currentLeader") != self.world.team_name:
                auc["_last_rival_bid"] = high

            if anti_dnq:
                # Emergency anti-DNQ: bid up to 60% of cash on any remaining store
                max_bid = min(self.world.balance - committed, int(self.world.balance * 0.60))
            elif have_one:
                # If Slot 1 was a cheap bargain (<20k spent), allow Slot 2 to bid full Hub value;
                # if we already bought an expensive Hub, keep Slot 2 patient early for 4k bargains.
                spent_so_far = max(0, start_cash - (self.world.balance - committed))
                if spent_so_far > 20_000 and rounds_elapsed_frac < 0.35 and unowned_count > 10:
                    max_bid = min(store_cap, cash_avail, 4_000)
                else:
                    max_bid = min(store_cap, cash_avail)
            else:
                # Slot 1 (Hub Target), plus late-round free-store bargain grab when high == 0
                if slot1_cut > 0 and store_cap < slot1_cut:
                    if high == 0 and ms_rem <= snipe_trigger_ms + 350 and store_cap >= 1_000:
                        max_bid = min(store_cap, cash_avail, 1_500)
                    else:
                        continue
                else:
                    max_bid = min(store_cap, cash_avail)

            if max_rival_cash is not None and max_rival_cash > 0:
                max_bid = min(max_bid, max_rival_cash + 1)

            auc["_our_cap"] = max_bid
            if max_bid <= 0 or high >= max_bid:
                continue

            step = max(100, min(800, int(max_bid * 0.04)))
            if ms_rem <= snipe_trigger_ms:
                # Final snipe: jump decisively up to max_bid
                if anti_dnq or (not have_one and store_cap >= 50_000):
                    jump_frac, cap_frac, min_jump = 0.30, 0.40, 2000
                elif have_one:
                    jump_frac, cap_frac, min_jump = 0.15, 0.35, 300
                else:
                    jump_frac, cap_frac, min_jump = 0.22, 0.30, 1200
                snipe_jump = max(step, min(int(max_bid * cap_frac), max(min_jump, int(high * jump_frac))))
                offer = min(max_bid, high + snipe_jump)
            else:
                # Early probe without revealing max_bid
                offer = min(max_bid, max(high + step, int(max_bid * 0.25)))

            if offer > high and offer <= (self.world.balance - committed):
                log.info(
                    f"[AUCTION] Bidding {offer} on '{auc.get('storeName')}' "
                    f"(high={high}, cap={max_bid}, dnq={anti_dnq}, slot2={have_one}, ms_rem={ms_rem:.0f})"
                )
                if ms_rem > snipe_trigger_ms:
                    self._probed_rounds.add(rid)
                self.last_bid_ts = time.time()
                self.api.bid(rid, offer)
                break
