import contextlib
import logging
import math
import random
import threading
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


def _apply_bid_jitter(offer: int, high: int, upper_bound: int, rng: random.Random) -> int:
    """Task 1.4: Add non-round jitter (+-1..+-97) while staying strictly in (high, upper_bound]."""
    if upper_bound <= high:
        return offer
    # Try up to 8 draws to land on a non-round amount (not ending in 0) within bounds
    for _ in range(8):
        delta = rng.randint(1, 97) * (1 if rng.random() < 0.6 else -1)
        cand = offer + delta
        if cand <= high:
            cand = min(upper_bound, high + rng.randint(1, 97))
        elif cand > upper_bound:
            cand = max(high + 1, upper_bound - rng.randint(1, 97))
        if high < cand <= upper_bound and (cand % 10 != 0):
            return cand
    # Deterministic fallback: nudge by +1 or -1 off a multiple of 10
    cand = max(high + 1, min(upper_bound, offer))
    if cand % 10 == 0:
        if cand + 1 <= upper_bound:
            cand += 1
        elif cand - 1 > high:
            cand -= 1
    return cand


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
    use_real_npv: bool = True,
    use_hub_filler_plan: bool = True,
    effective_cost: float | None = None,
) -> tuple[dict[int, int], dict[int, float]]:
    """
    Compute per-store absolute NPV over `playing_ticks` and auction bid caps.
    When `use_real_npv=True` (Task 1.1):
      - r0 = 3.0 for all rivals in AUCTION
      - p* = max((R + c) / 2, R * (1 - shelf / maxDem))
      - sales_cap_i = min(shelfCapacity_i, maxDem_i * (1 - p* / R))
      - V_i = (p* - c) * sales_cap_i * playing_ticks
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

    # Conservative competitive unit margin for legacy path
    est_unit_margin = max(2.0, (reservation_price - wholesale_avg) * 0.30)
    # Effective unit procurement cost c (~21-22 when wholesale_avg ~20)
    c_eff = (
        float(effective_cost)
        if effective_cost is not None
        else max(1.0, float(wholesale_avg) * 1.075)
    )
    r0 = 3.0
    res_p = max(c_eff + 2.0, float(reservation_price))
    ticks_eff = max(50, int(playing_ticks))

    flows: dict[int, float] = {}
    npvs: dict[int, float] = {}

    for sid, st in stores.items():
        raw_demand = 0.0
        for zid, z in zones.items():
            store_ids = z.get("storeIds", [])
            if sid in store_ids and store_ids:
                n_rivals = max(0, len(store_ids) - 1)
                share = r0 / (r0 + n_rivals * r0)
                base_share = float(z.get("population", 0)) * share * demand_per_customer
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
                    n_rivals = max(0.0, float(n_m) - 1.0)
                    share = r0 / (r0 + n_rivals * r0)
                    base_share = float(z.get("population", 0)) * share * demand_per_customer
                    k_owned = owned_in_zone.get(z.get("id"), 0)
                    if k_owned > 0 and sid not in owned_ids:
                        base_share *= 0.55 if k_owned == 1 else 0.35
                    raw_demand += base_share

        shelf_cap = float(st.get("shelfCapacity", 200))
        if raw_demand <= 0:
            raw_demand = shelf_cap * 0.5

        if use_real_npv:
            # Task 1.1: optimal clearing price p* = max((R+c)/2, R*(1 - shelf/maxDem))
            p_unconstrained = 0.5 * (res_p + c_eff)
            p_clear = res_p * max(0.0, 1.0 - (shelf_cap / max(1e-6, raw_demand)))
            p_star = max(p_unconstrained, p_clear)
            p_star = max(c_eff + 0.5, min(res_p - 0.5, p_star))
            sales_cap = min(shelf_cap, raw_demand * max(0.0, 1.0 - (p_star / res_p)))
            profit_per_tick = max(0.0, (p_star - c_eff) * sales_cap)
            flows[sid] = sales_cap
            npvs[sid] = profit_per_tick * ticks_eff
        else:
            eff_flow = min(shelf_cap, raw_demand)
            flows[sid] = eff_flow
            # Legacy discounted NPV
            npvs[sid] = eff_flow * est_unit_margin * ticks_eff * 0.085

    sorted_npvs = sorted(npvs.values(), reverse=True)
    top_10_idx = min(len(sorted_npvs) - 1, max(0, int(len(sorted_npvs) * 0.10) - 1)) if sorted_npvs else 0
    top_10_npv = sorted_npvs[top_10_idx] if sorted_npvs else 1.0
    max_npv = sorted_npvs[0] if sorted_npvs else 1.0

    if use_hub_filler_plan:
        # Task 1.2: Reserve ~13.5k (13-14k) for starting a 300+ u/tick hub with short contracts
        working_capital = min(13_500, int(balance * 0.14)) if balance >= 30_000 else int(balance * 0.18)
        max_auction_budget = max(0, balance - working_capital)
        top_cap_ceiling = min(max_auction_budget, int(86_500 * cap_mult))
    else:
        working_capital = min(10_000, int(balance * 0.12)) if balance >= 30_000 else int(balance * 0.15)
        max_auction_budget = max(0, balance - working_capital)
        top_cap_ceiling = min(max_auction_budget, int(90_000 * cap_mult))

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
        # Never pay more than 22% of gross 500-tick profit V_i (ensures >=4.5x ROI and caps weak stores)
        econ_cap = npv * 0.22 if use_real_npv else npv
        caps[sid] = max(1_000, min(top_cap_ceiling, int(round(min(raw_cap, econ_cap)))))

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

    def __init__(self, api: GameAPI, world: WorldState, world_lock: threading.Lock | None = None):
        self.api = api
        self.world = world
        self.world_lock = world_lock
        self._rtt_lock = threading.Lock()
        self.last_bid_ts = 0.0
        self._start_cash = 0
        self._rtt_p90_ms: float | None = None
        self._probed_rounds: set[int] = set()
        self._seen_round_ids: set[int] = set()
        self._total_auction_rounds_est: int = 0
        self._rng = random.Random()

    def _state_lock(self):
        return self.world_lock if self.world_lock is not None else contextlib.nullcontext()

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
        if self._rtt_p90_ms is None:
            with self._rtt_lock:
                if self._rtt_p90_ms is None:
                    measured_rtt = min(450.0, max(5.0, measure_rtt_p90_ms(self.api)))
                    with self._state_lock():
                        self._rtt_p90_ms = measured_rtt
                        if self.world.clock_offset_ms == 0.0:
                            api_off = getattr(self.api, "last_server_offset_ms", None)
                            if isinstance(api_off, (int, float)):
                                self.world.clock_offset_ms = float(api_off)
                        log.info(
                            f"Measured RTT_p90={self._rtt_p90_ms:.1f} ms | clock_offset={self.world.clock_offset_ms:.1f} ms"
                        )

        bid_request: tuple[int, int, str, int, bool, bool, float, bool] | None = None
        with self._state_lock():
            if self.world.balance > self._start_cash:
                self._start_cash = self.world.balance

            if not self.world.open_auctions:
                return

            live_rtt = getattr(self.api, "last_rtt_ms", None)
            if isinstance(live_rtt, (int, float)) and live_rtt > 0:
                clamped_rtt = min(450.0, max(5.0, float(live_rtt)))
                alpha = 0.35 if clamped_rtt > self._rtt_p90_ms else 0.03
                self._rtt_p90_ms = (1.0 - alpha) * self._rtt_p90_ms + alpha * clamped_rtt
            if self.world.clock_offset_ms == 0.0:
                api_off = getattr(self.api, "last_server_offset_ms", None)
                if isinstance(api_off, (int, float)):
                    self.world.clock_offset_ms = float(api_off)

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
            flags = self.world.flags

            npv_caps, npv_vals = compute_npv_caps(
                stores=self.world.stores,
                zones=self.world.zones,
                wholesale_avg=self.world.wholesale_avg,
                reservation_price=self.world.reservation_price,
                balance=start_cash,
                playing_ticks=est_playing_ticks,
                demand_per_customer=self.world.demand_per_customer,
                owned_store_ids=owned_ids | leading_ids,
                cap_mult=self.world.auction_cap_mult,
                use_real_npv=flags.auction_real_npv,
                use_hub_filler_plan=flags.auction_hub_filler_plan,
            )

            # Update value ranks (0 = highest V_i) for Task 1.3 & 1.7
            ranked_sids = sorted(npv_vals.keys(), key=lambda s: npv_vals.get(s, 0.0), reverse=True)
            for rk, s_id in enumerate(ranked_sids):
                self.world.store_value_ranks[s_id] = rk

            # Compute surplus (V_i - expected_price) for Task 1.3 target selection
            store_expected_price: dict[int, float] = {}
            store_surplus: dict[int, float] = {}
            for s_id, v_i in npv_vals.items():
                rk = self.world.store_value_ranks.get(s_id, total_stores // 2)
                exp_p = self.world.expected_price_for_rank(rk, total_stores, start_cash)
                store_expected_price[s_id] = exp_p
                store_surplus[s_id] = v_i - exp_p

            have_one = (len(owned) + leading_open) >= 1
            if flags.auction_hub_filler_plan:
                # Task 1.2: Keep ~13.5k working capital for Slot 1 hub; keep >= 10k when shopping for Slot 2 filler
                reserve_cash = (
                    min(10_000, int(start_cash * 0.10))
                    if have_one
                    else min(13_500, int(start_cash * 0.14))
                )
            else:
                reserve_cash = 5_000 if have_one else min(10_000, int(start_cash * 0.12))
            cash_avail = self.world.balance - committed - reserve_cash
            if cash_avail <= 0:
                return

            max_rival_cash = self.world.max_rival_cash_with_slots(max_stores)

            now_ms = self.world.server_now_ms()
            round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)
            if flags.auction_firm_final_bid:
                # Task 1.3: Single firm final bid at ~250-350ms before close (adjusted for high RTT)
                if self._rtt_p90_ms >= 120.0:
                    snipe_trigger_ms = min(1250.0, 320.0 + self._rtt_p90_ms * 1.60 + self._rng.uniform(-15.0, 15.0))
                    min_send_ms = max(20.0, self._rtt_p90_ms * 0.35)
                else:
                    snipe_trigger_ms = max(
                        250.0,
                        min(350.0, 260.0 + self._rtt_p90_ms * 0.90 + self._rng.uniform(-20.0, 20.0)),
                    )
                    min_send_ms = max(20.0, self._rtt_p90_ms * 0.45 + 10.0)
            else:
                if self._rtt_p90_ms >= 120.0:
                    snipe_trigger_ms = min(1250.0, 320.0 + self._rtt_p90_ms * 1.60 + self._rng.uniform(-15.0, 15.0))
                    min_send_ms = max(20.0, self._rtt_p90_ms * 0.35)
                else:
                    snipe_trigger_ms = 140.0 + self._rtt_p90_ms * 1.15 + self._rng.uniform(-15.0, 15.0)
                    min_send_ms = max(20.0, self._rtt_p90_ms * 0.45 + 10.0)
            snipe_trigger_ms = max(90.0, snipe_trigger_ms)

            rem_caps = sorted((npv_caps.get(st.get("id"), 0) for st in unowned_stores), reverse=True)
            rem_surplus = sorted((store_surplus.get(st.get("id"), 0.0) for st in unowned_stores), reverse=True)
            if rounds_elapsed_frac < 0.40:
                slot1_frac = 0.20 if flags.auction_firm_final_bid else 0.18
            elif rounds_elapsed_frac < 0.70:
                slot1_frac = 0.38 if flags.auction_firm_final_bid else 0.35
            else:
                slot1_frac = 0.65
            slot1_cut = 0
            slot1_surplus_cut = 0.0
            if rem_caps and not have_one:
                k_idx = min(len(rem_caps) - 1, max(0, int(len(rem_caps) * slot1_frac) - 1))
                slot1_cut = rem_caps[k_idx]
                slot1_surplus_cut = rem_surplus[k_idx]

            slot2_cut = 0
            if rem_caps and have_one and unowned_count > 8:
                slot2_frac = 0.45 if rounds_elapsed_frac < 0.65 else 0.70
                k2_idx = min(len(rem_caps) - 1, max(0, int(len(rem_caps) * slot2_frac) - 1))
                slot2_cut = rem_caps[k2_idx]

            for a_obs in self.world.open_auctions.values():
                self._seen_round_ids.add(a_obs["roundId"])
            # Supply-aware Anti-DNQ: only panic when unowned supply is genuinely tightening vs rival open slots
            if len(self.world.rival_balances) >= 4:
                owned_by_team: dict[str, int] = {}
                for st in self.world.stores.values():
                    own = st.get("owner")
                    if own:
                        owned_by_team[own] = owned_by_team.get(own, 0) + 1
                open_slots = sum(
                    max(0, max_stores - owned_by_team.get(t, 0))
                    for t in self.world.rival_balances
                )
                anti_dnq = (len(owned) + leading_open == 0) and (
                    unowned_count <= 6
                    or (
                        unowned_count <= open_slots + 2
                        and len(self._seen_round_ids) >= max(16, int(self._total_auction_rounds_est * 0.72))
                    )
                )
            else:
                anti_dnq = (len(owned) + leading_open == 0) and (
                    unowned_count <= 8
                    or len(self._seen_round_ids) >= max(14, int(self._total_auction_rounds_est * 0.55))
                )

            if flags.auction_firm_final_bid:
                # Task 1.3: Order target stores by (deadline, -surplus) where surplus = V_i - expected_price
                candidates = sorted(
                    self.world.open_auctions.values(),
                    key=lambda a: (
                        int(a.get("endsAtEpochMs") or 0),
                        -store_surplus.get(self._resolve_store_id(a), 0.0),
                    ),
                )
            else:
                candidates = sorted(
                    self.world.open_auctions.values(),
                    key=lambda a: (int(a.get("endsAtEpochMs") or 0), -npv_caps.get(self._resolve_store_id(a), 0)),
                )

            cooldown_ms = cooldown * 1000.0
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
                    if ms_rem > window or ms_rem < min_send_ms:
                        continue
                    if ms_rem > snipe_trigger_ms:
                        # Task 1.5: Probe is optional (flag) and must never eat into the final-bid cooldown window
                        if not flags.auction_probe_enabled:
                            continue
                        if rid in self._probed_rounds or ms_rem < (snipe_trigger_ms + cooldown_ms + 120.0):
                            continue

                store_cap = npv_caps.get(sid_auc, 10_000)
                high = int(auc.get("currentHighBid", 0))
                if auc.get("currentLeader") and auc.get("currentLeader") != self.world.team_name:
                    auc["_last_rival_bid"] = high

                if anti_dnq:
                    max_bid = min(self.world.balance - committed, int(self.world.balance * 0.60))
                elif have_one:
                    if flags.auction_hub_filler_plan:
                        # Task 1.2: Slot 2 = best cheap filler under ~10-17k; never overpay on slot 2
                        scale = max(0.1, start_cash / 100_000.0)
                        slot2_ceiling = int((12_000 if rounds_elapsed_frac < 0.55 else 17_000) * scale)
                        if slot2_cut > 0 and store_cap < slot2_cut and high > int(4_000 * scale):
                            continue
                        max_bid = min(store_cap, cash_avail, slot2_ceiling)
                    else:
                        if slot2_cut > 0 and store_cap < slot2_cut:
                            continue
                        spent_so_far = max(0, start_cash - (self.world.balance - committed))
                        if spent_so_far > 70_000 and rounds_elapsed_frac < 0.20 and unowned_count > 12:
                            max_bid = min(store_cap, cash_avail, 12_000)
                        else:
                            max_bid = min(store_cap, cash_avail)
                else:
                    if flags.auction_firm_final_bid:
                        # Task 1.3: Qualify by surplus (V_i - expected_price) OR top cap
                        cur_surplus = store_surplus.get(sid_auc, 0.0)
                        if slot1_cut > 0 and store_cap < slot1_cut and cur_surplus < slot1_surplus_cut:
                            continue
                    elif slot1_cut > 0 and store_cap < slot1_cut:
                        continue
                    eff_cap = store_cap
                    if rounds_elapsed_frac < 0.35 and unowned_count > 16:
                        comp_cnt = sum(
                            1
                            for st in unowned_stores
                            if st.get("id") != sid_auc and npv_caps.get(st.get("id"), 0) >= store_cap * 0.95
                        )
                        if comp_cnt >= 2:
                            wait_disc = min(0.06, 0.025 * comp_cnt)
                            eff_cap = max(12_000, int(store_cap * (1.0 - wait_disc)))
                        n_teams = max(len(self.world.rival_balances), len(self.world.team_display_names))
                        if n_teams >= 6 and len(self.world.stores) >= n_teams * max_stores * 1.25:
                            eff_cap = min(eff_cap, int(start_cash * 0.84))
                    max_bid = min(eff_cap, cash_avail)

                if max_rival_cash is not None and max_rival_cash > 0:
                    max_bid = min(max_bid, max_rival_cash + 1)

                auc["_our_cap"] = max_bid
                if max_bid <= 0 or high >= max_bid:
                    continue

                step = max(100, min(800, int(max_bid * 0.04)))
                is_probe = ms_rem > snipe_trigger_ms
                if not is_probe:
                    if flags.auction_firm_final_bid:
                        # Task 1.3: Single firm bid = min(cap_valoare, estimare_max_rival)
                        rank_prior = store_expected_price.get(sid_auc, float(max_bid))
                        if flags.auction_rank_memory and self.world.close_loss_rate > 0.30:
                            rank_prior *= 1.0 + 0.12 * self.world.close_loss_rate
                        est_max_rival = rank_prior
                        if max_rival_cash is not None and max_rival_cash > 0:
                            est_max_rival = min(est_max_rival, float(max_rival_cash + 1))

                        if have_one and not anti_dnq:
                            # Slot 2 filler: stay lean, don't blow budget above high unnecessarily
                            est_max_rival = min(
                                est_max_rival,
                                max(float(high + 1_200), high * 1.40, rank_prior * 0.70),
                            )
                        else:
                            # Slot 1 target: when value_cap >> high (e.g. 84k vs 23k), let cap & prior pull bid up
                            # into a winning zone (e.g. 30-35k+) rather than a timid high+28%
                            if max_bid >= high * 2.0:
                                cap_pull = high + max(2_500.0, 0.18 * max(0.0, float(max_bid - high)))
                                est_max_rival = max(est_max_rival, cap_pull)

                        offer = min(max_bid, int(round(est_max_rival)))
                        if offer <= high:
                            offer = min(max_bid, max(high + step, int(high * 1.15) + 500))
                    else:
                        if anti_dnq or (not have_one and store_cap >= 45_000):
                            jump_frac, cap_frac, min_jump = 0.38, 0.50, 2600
                        elif have_one:
                            jump_frac, cap_frac, min_jump = 0.25, 0.40, 1200
                        else:
                            jump_frac, cap_frac, min_jump = 0.28, 0.38, 1600
                        snipe_jump = max(step, min(int(max_bid * cap_frac), max(min_jump, int(high * jump_frac))))
                        offer = min(max_bid, high + snipe_jump)
                else:
                    if have_one and high <= 200:
                        continue
                    offer = min(max_bid, max(high + step, int(max_bid * 0.25)))

                if flags.auction_bid_jitter:
                    upper_b = min(max_bid, self.world.balance - committed)
                    offer = _apply_bid_jitter(offer, high, upper_b, self._rng)

                if offer > high and offer <= (self.world.balance - committed):
                    log.info(
                        f"[AUCTION] Bidding {offer} on '{auc.get('storeName')}' "
                        f"(high={high}, cap={max_bid}, rank={self.world.store_value_ranks.get(sid_auc, -1)}, "
                        f"V={npv_vals.get(sid_auc, 0.0):.0f}, dnq={anti_dnq}, slot2={have_one}, ms_rem={ms_rem:.0f})"
                    )
                    if is_probe:
                        self._probed_rounds.add(rid)
                    auc["_our_last_bid"] = offer
                    auc["_bid_ms_rem"] = ms_rem
                    self.last_bid_ts = time.time()
                    bid_request = (rid, offer)
                    break

        if bid_request is not None:
            self.api.bid(bid_request[0], bid_request[1])
