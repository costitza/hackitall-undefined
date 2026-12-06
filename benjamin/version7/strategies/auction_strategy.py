import contextlib
import logging
import threading
import time

from api_client import GameAPI
from world_state import WorldState

log = logging.getLogger("AuctionStrategy")


def measure_rtt_ms(api: GameAPI) -> float:
    """Measure minimum REST round-trip latency (ms) without jitter."""
    samples = []
    for _ in range(3):
        t0 = time.perf_counter()
        try:
            api.get_game_state()
            samples.append((time.perf_counter() - t0) * 1000.0)
        except Exception:
            pass
    return min(samples) if samples else 35.0


def compute_vorp_caps(
    stores: dict,
    zones: dict,
    wholesale_avg: float,
    balance: int,
    demand_per_customer: float = 1.5,
    num_teams: int = 20,
    max_stores: int = 2,
) -> dict[int, int]:
    """
    Compute per-store auction bid caps based on Value Over Replacement Outpost (VORP),
    completely independent of unknown playingTicks during the AUCTION phase.
    """
    flows: dict[int, float] = {}
    for sid, st in stores.items():
        raw_demand = 0.0
        for z in zones.values():
            store_ids = z.get("storeIds", [])
            if sid in store_ids and store_ids:
                active_competitors = max(1.0, len(store_ids) * 0.90)
                raw_demand += (float(z.get("population", 0)) * demand_per_customer) / active_competitors
        if raw_demand <= 0 and st.get("zoneNames"):
            zone_by_name = {z.get("name"): z for z in zones.values()}
            avg_members = max(2.5, len(stores) / max(1, len(zones)))
            for zn in st["zoneNames"]:
                z = zone_by_name.get(zn)
                if z:
                    n_m = len(z.get("storeIds", [])) or avg_members
                    raw_demand += (float(z.get("population", 0)) * demand_per_customer) / max(1.0, n_m * 0.65)
        shelf_cap = float(st.get("shelfCapacity", 200))
        if raw_demand <= 0:
            raw_demand = shelf_cap * 0.5
        flows[sid] = min(shelf_cap, raw_demand)

    sorted_flows = sorted(flows.values(), reverse=True)
    rep_idx = min(len(sorted_flows) - 1, max(1, num_teams * max_stores - 1)) if sorted_flows else 0
    replacement_flow = sorted_flows[rep_idx] if sorted_flows else 0.0

    # Reserve ~12k-16k working capital (like cockson v3) to unlock ~84k-88k for top mega-hubs.
    top_flow = sorted_flows[0] if sorted_flows else 100.0
    working_capital = max(12_000, min(16_000, int(top_flow * max(10.0, wholesale_avg) * 1.1)))
    total_auction_budget = max(0, balance - working_capital)

    top2_excess = sum(max(1.0, f - replacement_flow) for f in sorted_flows[:max_stores]) if sorted_flows else 1.0

    caps: dict[int, int] = {}
    for sid, fl in flows.items():
        excess = max(0.0, fl - replacement_flow)
        if excess <= 0:
            caps[sid] = max(500, int(total_auction_budget * 0.08))
        else:
            share = (excess / max(1.0, top2_excess)) ** 0.70
            caps[sid] = min(int(total_auction_budget * 0.82), max(12_000, int(total_auction_budget * share * 1.30)))
    return caps


class AuctionStrategy:
    """
    VORP + RTT-Calibrated Sniping Auction Strategy (Version 6):
      - Ranks every store on the map by Value Over Replacement Outpost (VORP).
      - Allocates ~80% of available auction budget proportionally to excess_flow vs replacement store.
      - Snipes right before round close at endsAtEpochMs - (rtt_ms + 135).
    """

    def __init__(self, api: GameAPI, world: WorldState, world_lock: threading.Lock | None = None):
        self.api = api
        self.world = world
        self.world_lock = world_lock
        self._rtt_lock = threading.Lock()
        self.last_bid_ts = 0.0
        self._start_cash = 0
        self._rtt_ms: float | None = None
        self._probed_rounds: set[int] = set()
        self._seen_round_ids: set[int] = set()
        self._seen_round_highs: dict[int, tuple[int, int]] = {}  # roundId -> (storeId, high)
        self._market_ratios: list[float] = []

    def _state_lock(self):
        return self.world_lock if self.world_lock is not None else contextlib.nullcontext()

    def _update_market_ratios(self, vorp_caps: dict[int, int]) -> float:
        open_ids = set(self.world.open_auctions.keys())
        for rid, (sid, high) in list(self._seen_round_highs.items()):
            if rid not in open_ids:
                cap = vorp_caps.get(sid, 0)
                if high > 0 and cap > 0:
                    self._market_ratios.append(min(1.15, max(0.10, high / cap)))
                    if len(self._market_ratios) > 12:
                        self._market_ratios.pop(0)
                self._seen_round_highs.pop(rid, None)
        for rid, auc in self.world.open_auctions.items():
            sid = self._resolve_store_id(auc)
            if sid:
                self._seen_round_highs[rid] = (sid, int(auc.get("currentHighBid", 0)))
        if not self._market_ratios:
            return 0.55
        w_sum, v_sum, w = 0.0, 0.0, 1.0
        for r in reversed(self._market_ratios):
            w_sum += w
            v_sum += w * r
            w *= 0.65
        return (v_sum + 1.5 * 0.55) / (w_sum + 1.5)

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
        if self._rtt_ms is None:
            with self._rtt_lock:
                if self._rtt_ms is None:
                    measured_rtt = min(450.0, max(5.0, measure_rtt_ms(self.api)))
                    with self._state_lock():
                        self._rtt_ms = measured_rtt
                        if self.world.clock_offset_ms == 0.0:
                            api_off = getattr(self.api, "last_server_offset_ms", None)
                            if isinstance(api_off, (int, float)):
                                self.world.clock_offset_ms = float(api_off)
                        log.info(f"Measured RTT={self._rtt_ms:.1f} ms | clock_offset={self.world.clock_offset_ms:.1f} ms")

        bid_req: tuple[int, int] | None = None
        with self._state_lock():
            if self.world.balance > self._start_cash:
                self._start_cash = self.world.balance

            if not self.world.open_auctions:
                return

            live_rtt = getattr(self.api, "last_rtt_ms", None)
            if isinstance(live_rtt, (int, float)) and live_rtt > 0:
                clamped = min(450.0, max(5.0, float(live_rtt)))
                alpha = 0.35 if clamped > self._rtt_ms else 0.03
                self._rtt_ms = (1.0 - alpha) * self._rtt_ms + alpha * clamped
            if self.world.clock_offset_ms == 0.0:
                api_off = getattr(self.api, "last_server_offset_ms", None)
                if isinstance(api_off, (int, float)):
                    self.world.clock_offset_ms = float(api_off)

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
            if time.time() - self.last_bid_ts < cooldown + 0.04:
                return

            committed = sum(
                int(a.get("currentHighBid", 0))
                for a in self.world.open_auctions.values()
                if a.get("currentLeader") == self.world.team_name
            )
            start_cash = self._start_cash or self.world.balance or 100_000
            num_teams = max(len(self.world.team_display_names), 20) if len(self.world.stores) >= 30 else max(len(self.world.team_display_names), 8)
            vorp_caps = compute_vorp_caps(
                self.world.stores,
                self.world.zones,
                self.world.wholesale_avg,
                start_cash,
                demand_per_customer=self.world.demand_per_customer,
                num_teams=num_teams,
                max_stores=max_stores,
            )

            base_reserve = 10_000 if (len(owned) + leading_open >= 1 and len(self.world.stores) >= 24) else 12_000
            reserve_cash = base_reserve if len(self.world.stores) >= 24 else max(12_000, int(start_cash * 0.14))
            cash_avail = self.world.balance - committed - reserve_cash
            if cash_avail <= 0:
                return

            now_ms = self.world.server_now_ms()
            round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)
            unowned_stores = [st for st in self.world.stores.values() if not st.get("owner")]
            unowned_count = len(unowned_stores)

            if self._rtt_ms >= 120.0:
                snipe_trigger_ms = min(1250.0, 320.0 + self._rtt_ms * 1.60)
                min_send_ms = max(20.0, self._rtt_ms * 0.35)
            else:
                snipe_trigger_ms = self._rtt_ms + 175.0
                min_send_ms = max(25.0, self._rtt_ms * 0.45 + 15.0)
            market_ratio = self._update_market_ratios(vorp_caps)
            candidates = sorted(
                self.world.open_auctions.values(),
                key=lambda a: (int(a.get("endsAtEpochMs") or 0), -vorp_caps.get(self._resolve_store_id(a), 0)),
            )

            rem_caps = sorted(
                (vorp_caps.get(st.get("id"), 0) for st in unowned_stores),
                reverse=True,
            )
            early_cut = 0
            if unowned_count > max(6, slots_left * 4) and rem_caps:
                if len(owned) + leading_open >= 1:
                    frac = 0.45
                else:
                    frac = 0.15 if unowned_count > max(12, slots_left * 7) else 0.25
                k_idx = min(len(rem_caps) - 1, max(slots_left, int(len(rem_caps) * frac)) - 1)
                early_cut = rem_caps[k_idx]

            for a_obs in self.world.open_auctions.values():
                self._seen_round_ids.add(a_obs["roundId"])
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
                    if ms_rem > snipe_trigger_ms and rid in self._probed_rounds:
                        continue

                vorp_cap = vorp_caps.get(sid_auc, 15_000)
                desperate = (len(owned) + leading_open == 0) and (
                    unowned_count <= 4
                    or (len(self.world.open_auctions) <= 2 and unowned_count <= 6)
                    or len(self._seen_round_ids) >= max(14, int(max(len(self.world.stores), 20) * 0.55))
                )
                must_fill = unowned_count <= slots_left + 3
                if not (desperate or must_fill) and early_cut > 0 and vorp_cap < early_cut:
                    continue

                eff_vorp = vorp_cap
                if not (desperate or must_fill) and (len(owned) + leading_open == 0) and unowned_count > 24:
                    future_surplus = sorted(
                        (
                            max(0.0, vorp_caps.get(st.get("id"), 0) * (1.0 - market_ratio)) * 0.20
                            for st in unowned_stores
                            if st.get("id") != sid_auc
                        ),
                        reverse=True,
                    )
                    wait_cost = future_surplus[slots_left - 1] if len(future_surplus) >= slots_left else 0.0
                    wait_cost = min(wait_cost, vorp_cap * 0.15)
                    eff_vorp = max(12_000, int(vorp_cap - wait_cost))

                if desperate:
                    max_bid = max(vorp_cap, self.world.balance - committed - 10_000)
                elif must_fill:
                    max_bid = max(vorp_cap, cash_avail)
                else:
                    max_bid = min(eff_vorp, cash_avail)

                if max_bid <= 0:
                    continue

                high = int(auc.get("currentHighBid", 0))
                step = max(150, min(800, int(max_bid * 0.04)))
                is_probe = ms_rem > snipe_trigger_ms
                if not is_probe:
                    top_20_cut = rem_caps[min(len(rem_caps) - 1, max(0, int(len(rem_caps) * 0.20) - 1))] if rem_caps else 0
                    is_megahub = vorp_cap >= top_20_cut
                    is_scarce = unowned_count <= 10 or must_fill or desperate or is_megahub
                    if round_dur_s >= 6 and is_megahub:
                        jump_frac, cap_frac, min_jump = 0.35, 0.45, 2500
                    elif is_scarce:
                        jump_frac, cap_frac, min_jump = 0.20, 0.25, 1500
                    else:
                        jump_frac, cap_frac, min_jump = 0.12, 0.16, 900
                    snipe_jump = max(step, min(int(max_bid * cap_frac), max(min_jump, int(high * jump_frac))))
                    offer = min(max_bid, high + snipe_jump)
                else:
                    offer = min(max_bid, max(high + step, int(max_bid * 0.28)))

                if offer > high and offer <= (self.world.balance - committed):
                    log.info(
                        f"[AUCTION] Bidding {offer} on '{auc.get('storeName')}' "
                        f"(high={high}, vorp_cap={vorp_cap}, max_bid={max_bid}, ms_rem={ms_rem:.0f})"
                    )
                    if is_probe:
                        self._probed_rounds.add(rid)
                    self.last_bid_ts = time.time()
                    bid_req = (rid, offer)
                    break

        if bid_req is not None:
            self.api.bid(bid_req[0], bid_req[1])
