import contextlib
import logging
import math
import re
import threading
import time
from typing import List, Tuple

from api_client import GameAPI
from fast_sim import (
    SimContract,
    SimParams,
    SimStoreState,
    SimZone,
    simulate_store_tick,
    store_net_worth,
)
from world_state import WorldState

try:
    from strategies.milp_supply import RecedingHorizonSupplyPlanner
except ImportError:  # pragma: no cover
    from milp_supply import RecedingHorizonSupplyPlanner

log = logging.getLogger("BeamTradingStrategy")


def infer_zone_avg_price(
    prev_rating: float,
    new_rating: float,
    your_price: int,
    willing_demand: int,
    units_sold: int,
    prev_est_zone_avg: float,
    fulfillment_target: float = 0.8,
    reward_scale: float = 0.02,
    penalty_scale: float = 0.05,
    delta_scale: float = 0.05,
) -> float:
    """Algebraically invert the competitor weighted average price from observed rating delta."""
    if units_sold <= 0 or your_price <= 0 or abs(new_rating - prev_rating) < 1e-6:
        return prev_est_zone_avg

    if willing_demand > 0:
        gap = (units_sold / willing_demand) - fulfillment_target
        fulfillment_adj = gap * (reward_scale if gap >= 0 else penalty_scale)
    else:
        fulfillment_adj = 0.0

    observed_price_adj = (new_rating - prev_rating) - fulfillment_adj
    ratio = max(-0.35, min(0.35, observed_price_adj / max(1e-6, delta_scale)))
    if abs(1.0 - ratio) < 1e-4:
        return prev_est_zone_avg

    inferred = your_price / (1.0 - ratio)
    if inferred <= 1.0:
        return prev_est_zone_avg
    return 0.5 * inferred + 0.5 * prev_est_zone_avg


def rating_terminal_value(
    rating_gain: float,
    store_customers_per_rating: float,
    demand_per_customer: float,
    unit_margin: float,
    ticks_left: int,
    horizon: int = 5,
    cash_survival: bool = False,
    current_rating: float = 3.0,
    stocked_ratio: float = 0.0,
    extreme_low_stock_scarcity: bool = False,
    use_analytic: bool = False,
    is_capacity_bound: bool = False,
) -> float:
    """
    Shadow value of rating gained by the end of the Beam Search horizon.
    When `use_analytic=True` (Task 2.3):
      - 0 for capacity-bound stores (extra customers cannot be served)
      - Analytic dCustomers/dr * 1.5 * (1 - p/R) * margin * effective_ticks,
        capped by achievable rating gain (max ~0.006/tick and ceiling 5.0).
    """
    if ticks_left <= 12 or ticks_left <= horizon:
        return 0.0
    if use_analytic:
        if is_capacity_bound or current_rating >= 4.999:
            return 0.0
        rem_after_h = max(0, ticks_left - horizon)
        # Headroom to ceiling 5.0 at max realistic climb rate ~0.006/tick
        ticks_to_cap = max(0.0, (5.0 - min(5.0, current_rating)) / 0.006)
        # Discount future ticks modestly when cash-starved or near-empty shelf
        effective_horizon = min(float(rem_after_h), ticks_to_cap)
        if cash_survival:
            effective_horizon *= 0.25
        elif extreme_low_stock_scarcity and current_rating >= 2.5:
            effective_horizon *= 0.40
        elif stocked_ratio < 0.15 and current_rating >= 2.5:
            effective_horizon *= 0.35
        # Cap positive rating_gain by achievable gain over horizon (~0.006/tick)
        max_achievable = min(max(0.0, 5.0 - current_rating), 0.006 * max(1, horizon))
        eff_gain = min(rating_gain, max_achievable) if rating_gain > 0 else rating_gain
        return (
            eff_gain
            * store_customers_per_rating
            * demand_per_customer
            * unit_margin
            * effective_horizon
        )

    ticks_to_cap = int(max(20.0, (5.0 - min(4.99, current_rating)) / 0.015))
    effective_horizon = min(ticks_left - horizon, 55, ticks_to_cap)
    if cash_survival:
        weight = 0.15
    elif extreme_low_stock_scarcity and current_rating >= 2.5:
        weight = 0.35
    elif stocked_ratio < 0.15 and current_rating >= 2.5:
        # Nearly empty shelf: earn margin to restock instead of undercutting for customers we cannot feed
        weight = 0.25
    elif current_rating >= 4.70:
        # Harvest margin above zone_avg at top rating
        weight = 0.05
    elif current_rating >= 4.30:
        weight = 0.14
    elif current_rating >= 3.85:
        weight = 0.28
    elif current_rating < 2.2 and ticks_left > 25:
        weight = 1.05
    else:
        weight = 0.50
    return (
        rating_gain
        * store_customers_per_rating
        * demand_per_customer
        * unit_margin
        * effective_horizon
        * weight
    )


class BeamTradingStrategy:
    """
    Version 9 Beam Trading + Receding-Horizon MILP Supply Strategy:
      1. Joint Multi-Store Receding-Horizon MILP Supply Planner (HiGHS, H=min(30, ticks_left))
         with clean fallback to v8 Adaptive Supply Manager
      2. Global Spy (zone-stats) detects empty/idle rivals & reconstructs zone avg prices
      3. Beam Search (horizon=5) receiving exact planned_deliveries (including T+2)
         with Cash Survival Mode and End-of-Game Liquidation
    """

    def __init__(
        self,
        api: GameAPI,
        world: WorldState,
        horizon: int = 5,
        beam_width: int = 6,
        supply_planner: RecedingHorizonSupplyPlanner | None = None,
        world_lock: threading.Lock | None = None,
    ):
        self.api = api
        self.world = world
        self.horizon = horizon
        self.beam_width = beam_width
        self.supply_planner = supply_planner or RecedingHorizonSupplyPlanner()
        self.world_lock = world_lock
        self.last_planned_deliveries: dict[int, dict[int, int]] = {}
        self.learned_max_dur: int | None = None
        self._duration_probed: bool = False
        self.cancelled_ids: set[int] = set()
        self.congested_until: dict[int, int] = {}
        self.supplier_bump: dict[int, int] = {}
        self.stuck_rate: dict[int, float] = {}
        self._outcome_seen: set[int] = set()
        self.prev_store_obs: dict[int, tuple[int, float, int, int]] = {}
        self.observed_zone_avg: dict[int, float] = {}
        self.zone_avg_eff: dict[int, float] = {}           # Task 2.1: closed-loop EMA zone_avg_eff
        self.last_delta_rating_obs: dict[int, float] = {}  # Task 2.1/2.2: last observed Δrating
        self.last_pred_delta_rating: dict[int, float] = {} # Task 2.1: predicted Δrating from sim
        self.rating_residuals: dict[int, list[float]] = {} # Task 2.1: 20-tick rolling |pred - obs|
        self.sim_rating_unreliable: dict[int, bool] = {}   # Task 2.1: True if mean residual > 0.003
        self.last_est_sold: dict[int, int] = {}            # Task 2.1/2.5: sold/tick tracking
        self.idle_streak: dict[int, int] = {}
        self.stockout_streak: dict[int, int] = {}
        self._optimistic_contracts: list[tuple[int, int, int, int, int, int]] = []
        self._insufficient_cooldown_until_tick: int = -1

    def _state_lock(self):
        return self.world_lock if self.world_lock is not None else contextlib.nullcontext()

    def _estimate_uncapped_store_demand(self, st: dict) -> float:
        sid = st["id"]
        rating = float(st.get("rating", 3.0))
        zones = self._build_sim_zones(sid, rating)
        dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + rating
            if sum_r > 0:
                dem += (z.population * (rating / sum_r)) * self.world.demand_per_customer
        if dem <= 0:
            return max(1.0, float(st.get("shelfCapacity", 200)) * 0.85)
        return max(1.0, dem)

    def _estimate_store_demand(self, st: dict) -> float:
        return min(float(st.get("shelfCapacity", 200)), self._estimate_uncapped_store_demand(st))

    def decide_and_act(self):
        with self._state_lock():
            if self.world.phase == "FINISHED":
                return
            owned = self.world.my_stores()
            if not owned:
                return

            opt_ttl_ticks = 3 if getattr(self.world, "tick_interval_ms", 1000.0) < 750.0 else 1
            self._optimistic_contracts = [
                oc for oc in self._optimistic_contracts if oc[5] >= self.world.tick - opt_ttl_ticks
            ]

            supply_ratio = self.world.supply_demand_ratio()
            is_scarcity = supply_ratio < 1.05
            is_abundance = supply_ratio >= 1.25

            # Learn supplier queue-stuck rates from contracts that have passed their first activation tick.
            for cid, c in self.world.contracts.items():
                if cid in self._outcome_seen or (isinstance(cid, int) and cid < 0):
                    continue
                end_t = int(c.get("endTick") or 0)
                dur_t = int(c.get("durationTicks") or 1)
                sub_t = end_t - dur_t
                if self.world.tick < sub_t + 1:
                    continue
                self._outcome_seen.add(cid)
                sup_id = c.get("supplierId")
                if sup_id is not None:
                    sid_int = int(sup_id)
                    stuck = 1.0 if c.get("status") == "QUEUED" else 0.0
                    self.stuck_rate[sid_int] = 0.7 * self.stuck_rate.get(sid_int, 0.0) + 0.3 * stuck

            total_inv = sum(int(st.get("inventory", 0)) for st in owned)
            has_active_flow = any(
                c.get("status") == "ACTIVE" and int(c.get("endTick") or 0) > self.world.tick
                for c in self.world.contracts.values()
            )
            cancel_candidates: list[tuple[int, dict]] = []
            for cid, c in list(self.world.contracts.items()):
                if isinstance(cid, int) and cid < 0:
                    continue
                if c.get("status") == "QUEUED" and cid not in self.cancelled_ids:
                    end_tick = int(c.get("endTick") or 0)
                    dur_ticks = int(c.get("durationTicks") or 1)
                    submitted_tick = end_tick - dur_ticks
                    rem_ticks_left = end_tick - self.world.tick

                    if is_scarcity:
                        stuck_ticks = self.world.tick - submitted_tick
                        has_cushion = total_inv > 0 or has_active_flow or self.world.balance >= 8_000
                        worth_keeping = has_cushion and dur_ticks >= 10 and rem_ticks_left >= dur_ticks * 0.60
                        deadlocked = (
                            self.world.tick >= 3
                            and self.world.balance < 8_000
                            and total_inv == 0
                            and not has_active_flow
                            and stuck_ticks >= 2
                        )
                        should_cancel = (
                            (rem_ticks_left <= 2 and self.world.balance < 15_000)
                            or deadlocked
                            or (
                                self.world.tick >= 4
                                and self.world.balance < 8_000
                                and stuck_ticks >= 3
                                and not worth_keeping
                            )
                        )
                    else:
                        rem_after_now = max(0, rem_ticks_left)
                        stuck_ticks = self.world.tick - submitted_tick
                        worth_keeping = dur_ticks >= 10 and rem_after_now >= dur_ticks * 0.65
                        should_cancel = (
                            rem_ticks_left <= 2
                            or (self.world.tick >= 4 and self.world.balance < 10_000 and stuck_ticks >= 3)
                            or (stuck_ticks >= 4 and not worth_keeping)
                        )

                    if should_cancel:
                        cancel_candidates.append((cid, c))

            ticks_left_pre = max(0, self.world.playing_ticks - self.world.tick)
            min_contract_floor = max(100, int(self.world.lowest_supplier_price * 5))
            need_suppliers = (
                ticks_left_pre >= 2
                and self.world.balance >= min_contract_floor
                and self.world.tick >= self._insufficient_cooldown_until_tick
            ) or not self.world.suppliers

            need_probe = (
                not self._duration_probed
                and owned
                and self.world.suppliers
                and self.world.tick <= 2
                and not getattr(self.world, "playing_ticks_explicit", False)
            )
            probe_args = None
            if need_probe:
                self._duration_probed = True
                probe_sup = min(self.world.suppliers, key=lambda s: s["pricePerUnit"])
                probe_args = (probe_sup["id"], owned[0]["id"], probe_sup["pricePerUnit"])
            elif not self._duration_probed and owned and self.world.suppliers and self.world.tick <= 2:
                self._duration_probed = True

        # HTTP I/O Phase 1 (outside world_lock so SSE stream stays unblocked)
        for cid, c in cancel_candidates:
            if self.world.phase == "FINISHED":
                return
            if self.api.cancel_contract(cid):
                with self._state_lock():
                    self.cancelled_ids.add(cid)
                    end_tick = int(c.get("endTick") or 0)
                    dur_ticks = int(c.get("durationTicks") or 1)
                    submitted_tick = end_tick - dur_ticks
                    rem_ticks = max(0, end_tick - max(self.world.tick, submitted_tick))
                    c_qty = int(c.get("quantityPerTick") or c.get("qtyPerTick") or 0)
                    c_price = int(c.get("offeredPrice") or c.get("pricePerUnit") or 0)
                    if c_qty > 0 and c_price > 0 and rem_ticks > 0:
                        refund_pct = max(0.0, 1.0 - self.world.cancel_penalty_percent / 100.0)
                        self.world.balance += int(round(c_qty * c_price * rem_ticks * refund_pct))
                    sup_id = c.get("supplierId")
                    if sup_id is not None:
                        sid_int = int(sup_id)
                        self.congested_until[sid_int] = self.world.tick + 4
                        self.supplier_bump[sid_int] = min(3, self.supplier_bump.get(sid_int, 0) + 1)
                    self.world.contracts.pop(cid, None)
                    self._optimistic_contracts = [
                        oc for oc in self._optimistic_contracts
                        if not (oc[0] == c.get("storeId") and oc[1] == c_qty and oc[4] == end_tick)
                    ]
                    log.info(f"[TICK {self.world.tick}] Cancelled QUEUED contract {cid}")

        if probe_args is not None and self.world.phase != "FINISHED":
            ok, err = self.api.create_contract(probe_args[0], probe_args[1], 1, probe_args[2], 1_000_000_000)
            if not ok and err:
                m = re.search(r"limit of (\d+) ticks", err)
                if m:
                    with self._state_lock():
                        max_dur = int(m.group(1))
                        self.learned_max_dur = max_dur
                        frac = max(0.01, float(self.world.max_contract_fraction or 0.1))
                        est_ticks = max(self.world.playing_ticks, int(round(max_dur / frac)))
                        self.world.playing_ticks = est_ticks
                        log.info(f"Probed max contract duration={max_dur} -> estimated playingTicks={est_ticks}")

        if need_suppliers and self.world.phase != "FINISHED":
            try:
                fresh_sup = self.api.get_suppliers()
                with self._state_lock():
                    self.world.suppliers = fresh_sup
            except Exception:
                pass

        # CPU Planning Phase (brief lock, ~5-15 ms, zero HTTP calls for MILP/Beam)
        orders_to_submit: list = []
        plan_res = None
        used_fallback_orders = False
        with self._state_lock():
            if self.world.phase == "FINISHED":
                return
            owned = self.world.my_stores()
            if not owned:
                return

            if (
                not getattr(self.world, "playing_ticks_explicit", False)
                and self.world.phase == "PLAYING"
                and self.world.tick >= self.world.playing_ticks - 2
            ):
                self.world.playing_ticks = self.world.tick + 15

            ticks_left = max(0, self.world.playing_ticks - self.world.tick)
            server_max_dur = max(
                1,
                min(
                    self.world.playing_ticks,
                    math.floor(self.world.playing_ticks * self.world.max_contract_fraction),
                ),
            )
            if self.learned_max_dur is not None:
                server_max_dur = min(server_max_dur, self.learned_max_dur)

            store_demands = {st["id"]: self._estimate_store_demand(st) for st in owned}
            owned_sorted = sorted(owned, key=lambda s: store_demands[s["id"]], reverse=True)
            total_est_demand = max(1.0, sum(store_demands.values()))
            total_cash_budget = self.world.balance

            cash_survival = (self.world.balance < 15_000) and (self.world.tick <= 20)
            live_contracts = sum(
                1 for c in self.world.contracts.values() if c.get("status") in ("ACTIVE", "QUEUED")
            )

            supply_ratio = self.world.supply_demand_ratio()
            is_scarcity = supply_ratio < 1.05
            is_abundance = supply_ratio >= 1.25

            store_contexts: dict[int, tuple[SimParams, List[SimZone], float]] = {}
            for st in owned_sorted:
                sid = st["id"]
                eff_cost = self._effective_marginal_cost(sid)
                store_params = self._build_sim_params(marginal_cost=eff_cost)
                zones_base = self._build_sim_zones(sid, st["rating"])
                self._observe_zone_avg_algebraic(sid, st, zones_base, store_params)
                zones = self._build_sim_zones(sid, st["rating"])
                store_contexts[sid] = (store_params, zones, eff_cost)

            store_max_demands: dict[int, float] = {}
            store_target_prices: dict[int, float] = {}
            res_p = max(2.0, float(self.world.reservation_price))
            for st in owned_sorted:
                sid = st["id"]
                _, _, eff_cost = store_contexts[sid]
                cur_inv = int(st.get("inventory", 0) or 0)
                shelf_cap = max(1, int(st.get("shelfCapacity", 200) or 200))
                if cur_inv <= max(0, int(shelf_cap * 0.08)) and self.world.tick >= 3:
                    self.stockout_streak[sid] = self.stockout_streak.get(sid, 0) + 1
                else:
                    self.stockout_streak[sid] = 0
                base_dem = self._estimate_uncapped_store_demand(st)
                boost = 1.0 + 0.09 * min(4, self.stockout_streak.get(sid, 0))
                store_max_demands[sid] = base_dem * boost

                p_mid = (res_p + eff_cost) * 0.5
                p_zone = self.zone_avg_eff.get(sid) or self.observed_zone_avg.get(sid) or p_mid
                cur_rat = float(st.get("rating", 3.0) or 3.0)
                if self.world.flags.pricing_regime_policy and ticks_left > 12:
                    # Keep MILP demand target aligned with the active pricing regime
                    if cur_rat < 4.0 and ticks_left > 120:
                        margin_floor_p = eff_cost + 0.25 * max(0.0, res_p - eff_cost)
                        p_tgt = max(eff_cost + 2.0, margin_floor_p, p_zone * 0.94)
                    elif cur_rat >= 4.2 or ticks_left <= 120:
                        p_tgt = max(p_mid, p_zone * 1.07)
                    else:
                        p_tgt = 0.50 * p_zone + 0.50 * p_mid
                else:
                    p_tgt = 0.55 * p_zone + 0.45 * p_mid
                    prev_obs = self.prev_store_obs.get(sid)
                    if cur_inv < shelf_cap * 0.15:
                        if prev_obs is not None and prev_obs[2] > eff_cost + 3.0:
                            p_tgt = min(p_tgt, 0.50 * p_tgt + 0.50 * float(prev_obs[2]))
                    elif cur_rat >= 3.85 and cur_inv >= shelf_cap * 0.20:
                        harvest_frac = min(1.0, (cur_rat - 3.85) / 0.85)
                        p_harvest = max(p_mid, p_zone + 0.14 * max(0.0, res_p - eff_cost))
                        p_high = 0.25 * p_zone + 0.75 * p_harvest
                        p_tgt = (1.0 - harvest_frac) * p_tgt + harvest_frac * p_high
                    if prev_obs is not None and cur_inv >= shelf_cap * 0.25 and prev_obs[2] > eff_cost + 2.0:
                        p_tgt = 0.55 * p_tgt + 0.45 * float(prev_obs[2])
                store_target_prices[sid] = max(eff_cost + 2.0, min(res_p * 0.84, p_tgt))

            planned_deliveries: dict[int, dict[int, int]] = {st["id"]: {} for st in owned_sorted}
            can_attempt_buy = (
                ticks_left >= 2
                and live_contracts < 220
                and self.world.tick >= self._insufficient_cooldown_until_tick
            )
            if can_attempt_buy:
                plan_res = self.supply_planner.plan(
                    world=self.world,
                    owned_stores=owned_sorted,
                    server_max_dur=server_max_dur,
                    congested_until=self.congested_until,
                    supplier_bump=self.supplier_bump,
                    stuck_rate=self.stuck_rate,
                    optimistic_contracts=self._optimistic_contracts,
                    live_contracts_count=live_contracts,
                    store_max_demands=store_max_demands,
                    store_target_prices=store_target_prices,
                )
                deliv_source = (
                    plan_res.committed_deliveries
                    if plan_res.committed_deliveries is not None
                    else plan_res.planned_deliveries
                )
                planned_deliveries = {
                    st["id"]: dict(deliv_source.get(st["id"], {})) for st in owned_sorted
                }
                if not plan_res.used_fallback:
                    orders_to_submit = list(plan_res.orders)
                elif ticks_left >= 3:
                    used_fallback_orders = True

        # Fallback stays outside main lock if needed (rare path when HiGHS unavailable)
        if used_fallback_orders and self.world.phase != "FINISHED":
            live_contracts = self._run_v8_supply_fallback(
                owned_sorted=owned_sorted,
                store_demands=store_demands,
                total_est_demand=total_est_demand,
                total_cash_budget=total_cash_budget,
                store_contexts=store_contexts,
                ticks_left=ticks_left,
                server_max_dur=server_max_dur,
                is_scarcity=is_scarcity,
                is_abundance=is_abundance,
                cash_survival=cash_survival,
                live_contracts=live_contracts,
            )
            with self._state_lock():
                planned_deliveries = self._collect_contract_deliveries(owned_sorted, min(30, ticks_left))

        # HTTP I/O Phase 2: Submit MILP contracts (outside world_lock!)
        if orders_to_submit and self.world.phase != "FINISHED":
            live_rtt = getattr(self.api, "last_rtt_ms", None)
            rtt_eff = max(15.0, float(live_rtt)) if isinstance(live_rtt, (int, float)) and live_rtt > 0 else 50.0
            tick_ms_eff = max(200.0, float(getattr(self.world, "tick_interval_ms", 1000.0) or 1000.0))
            max_orders_submit = max(1, min(6, int(0.60 * tick_ms_eff / rtt_eff)))
            submit_budget_s = max(0.20, min(1.50, 0.60 * (tick_ms_eff / 1000.0)))
            submit_t0 = time.monotonic()
            submitted_count = 0
            for idx_ord, ord_item in enumerate(orders_to_submit):
                with self._state_lock():
                    if self.world.phase == "FINISHED":
                        return
                    cur_bal = self.world.balance
                    cur_tick = self.world.tick
                if (
                    live_contracts >= 220
                    or (submitted_count >= max_orders_submit)
                    or (submitted_count >= 1 and (time.monotonic() - submit_t0) > submit_budget_s)
                ):
                    self._remove_order_from_plan(planned_deliveries, ord_item)
                    continue
                sub_qty = ord_item.quantity_per_tick
                cost = sub_qty * ord_item.offered_price * ord_item.duration_ticks
                if cost > cur_bal:
                    sub_qty = int(cur_bal // max(1, ord_item.offered_price * ord_item.duration_ticks))
                    if sub_qty < 1:
                        self._remove_order_from_plan(planned_deliveries, ord_item)
                        continue
                    cost = sub_qty * ord_item.offered_price * ord_item.duration_ticks

                ok, err = self.api.create_contract(
                    ord_item.supplier_id,
                    ord_item.store_id,
                    sub_qty,
                    ord_item.offered_price,
                    ord_item.duration_ticks,
                )
                if ok:
                    submitted_count += 1
                    api_c = getattr(self.api, "last_created_contract", None)
                    with self._state_lock():
                        self.world.record_spend(cost)
                        self.world.record_optimistic_contract(
                            ord_item.supplier_id,
                            ord_item.store_id,
                            sub_qty,
                            ord_item.offered_price,
                            ord_item.duration_ticks,
                            api_contract=api_c,
                        )
                        sup_by_id = {int(s["id"]): s for s in self.world.suppliers}
                        sup = sup_by_id.get(ord_item.supplier_id)
                        if sup is not None:
                            sup["usedCapacity"] = int(sup.get("usedCapacity", 0)) + sub_qty
                        self._optimistic_contracts.append(
                            (
                                ord_item.store_id,
                                sub_qty,
                                ord_item.offered_price,
                                ord_item.duration_ticks,
                                self.world.tick + ord_item.duration_ticks,
                                self.world.tick,
                            )
                        )
                        live_contracts += 1
                        log.info(
                            f"[MILP-CONTRACT] Store {ord_item.store_id} <- {sub_qty} u/tick "
                            f"x {ord_item.duration_ticks} ticks @ {ord_item.offered_price} "
                            f"(cost={cost}, cash={self.world.balance})"
                        )
                else:
                    self._remove_order_from_plan(planned_deliveries, ord_item)
                    err_l = (err or "").lower()
                    if "wrong_phase" in err_l or "outside_game_map" in err_l:
                        with self._state_lock():
                            self.world.phase = "FINISHED"
                        return
                    if "game_reset" in err_l:
                        try:
                            gs = self.api.get_game_state()
                            with self._state_lock():
                                self.world.update_from_game_state(gs, self.api)
                        except Exception:
                            pass
                        return
                    if "insufficient" in err_l:
                        try:
                            me = self.api.get_me()
                            with self._state_lock():
                                if isinstance(me, dict) and "balance" in me:
                                    self.world.balance = int(me["balance"])
                                self._insufficient_cooldown_until_tick = self.world.tick + (
                                    3 if getattr(self.world, "tick_interval_ms", 1000.0) < 750.0 else 1
                                )
                        except Exception:
                            pass
                        for rem_ord in orders_to_submit[idx_ord + 1:]:
                            self._remove_order_from_plan(planned_deliveries, rem_ord)
                        break
                    if "duration" in err_l or "cap" in err_l or "limit" in err_l:
                        with self._state_lock():
                            self.learned_max_dur = max(2, ord_item.duration_ticks // 2)
                            log.info(f"Adapted max contract duration to {self.learned_max_dur}")

        # CPU Pricing Phase (brief lock, ~2-5 ms)
        pending_prices: list[tuple[dict, int, int, int, float, float]] = []
        with self._state_lock():
            if self.world.phase == "FINISHED":
                return
            self.last_planned_deliveries = planned_deliveries
            live_rtt_p = getattr(self.api, "last_rtt_ms", None)
            high_rtt_or_fast = (
                (isinstance(live_rtt_p, (int, float)) and live_rtt_p > 150.0)
                or getattr(self.world, "tick_interval_ms", 1000.0) < 750.0
            )
            ceil_r_p = max(1, int(math.ceil(self.world.reservation_price)))
            cur_tick_snap = self.world.tick

            for st_idx, st in enumerate(owned_sorted):
                sid = st["id"]
                sim_state = self._build_sim_store_state(st)
                store_params, zones, eff_cost = store_contexts[sid]

                prev_obs = self.prev_store_obs.get(sid)
                cur_inv = int(st.get("inventory", 0))
                shelf_cap = max(1, int(st.get("shelfCapacity", 200)))
                if prev_obs is not None:
                    prev_inv, _, prev_p, prev_deliv = prev_obs
                    if prev_inv > 0 and cur_inv >= prev_inv + prev_deliv:
                        self.idle_streak[sid] = self.idle_streak.get(sid, 0) + 1
                    else:
                        self.idle_streak[sid] = 0

                best_price = self._beam_search_price(
                    sim_state,
                    zones,
                    store_params,
                    ticks_left,
                    cash_survival=cash_survival,
                    planned_deliveries=planned_deliveries.get(sid),
                    store_id=sid,
                )

                # Task 2.2 / 2.5: Per-store regime policy (Invest / Harvest / Capacity-bound / A/B)
                regime_label = "BEAM"
                if self.world.flags.pricing_regime_policy and ticks_left > 12 and best_price < ceil_r_p:
                    reg_price, regime_label = self._apply_regime_policy(
                        sid=sid,
                        st=st,
                        sim_state=sim_state,
                        zones=zones,
                        params=store_params,
                        eff_cost=eff_cost,
                        ticks_left=ticks_left,
                        beam_price=best_price,
                        planned_deliveries=planned_deliveries.get(sid),
                        store_rank_idx=st_idx,
                        n_owned=len(owned_sorted),
                    )
                    if reg_price is not None:
                        best_price = reg_price

                streak = self.idle_streak.get(sid, 0)
                if streak >= 2 and cur_inv > 0 and prev_obs is not None and ticks_left > 12:
                    min_safe = max(1, int(math.ceil(eff_cost)) + 2)
                    best_price = min(best_price, max(min_safe, prev_obs[2] - 2 * (streak - 1)))

                old_price = int(st.get("price") or 0)
                # Task 2.4: Limit price change to +-2 per tick (outside empty-shelf shield & endgame)
                if (
                    self.world.flags.pricing_eff_cost_and_slew
                    and ticks_left > 12
                    and old_price > 0
                    and old_price < ceil_r_p
                    and best_price < ceil_r_p
                ):
                    if best_price > old_price + 2:
                        best_price = old_price + 2
                    elif best_price < old_price - 2:
                        best_price = old_price - 2

                # Task 2.1: Record 1-tick predicted delta rating for residual tracking next tick
                if self.world.flags.pricing_closed_loop_rating:
                    next_deliv_1 = sum(
                        c.qty_per_tick
                        for c in sim_state.contracts
                        if c.status == "ACTIVE" and c.end_tick >= sim_state.tick + 1
                    )
                    plan_d1 = (planned_deliveries.get(sid) or {}).get(sim_state.tick + 1, 0)
                    extra_d1 = max(0, int(plan_d1) - next_deliv_1)
                    pred_nxt = simulate_store_tick(
                        sim_state, zones, best_price, store_params, extra_delivery=extra_d1
                    )
                    self.last_pred_delta_rating[sid] = pred_nxt.rating - sim_state.rating

                if best_price != old_price:
                    if (
                        high_rtt_or_fast
                        and ticks_left > 12
                        and old_price > 0
                        and old_price < ceil_r_p
                        and best_price < ceil_r_p
                        and abs(best_price - old_price) <= 1
                    ):
                        best_price = old_price
                    else:
                        pending_prices.append(
                            (
                                st,
                                best_price,
                                cur_inv,
                                shelf_cap,
                                float(st.get("rating", 3.0)),
                                self.zone_avg_eff.get(sid, self.observed_zone_avg.get(sid, 0.0)),
                                regime_label,
                            )
                        )

                active_deliv = sum(
                    c.qty_per_tick
                    for c in sim_state.contracts
                    if c.status == "ACTIVE" and c.end_tick >= self.world.tick + 1
                )
                self.prev_store_obs[sid] = (
                    cur_inv,
                    float(st.get("rating", 3.0)),
                    best_price,
                    active_deliv,
                )

        # HTTP I/O Phase 3: Price updates (outside world_lock!)
        for st, best_price, cur_inv, shelf_cap, rating_val, zone_avg_disp, regime_label in pending_prices:
            if self.world.phase == "FINISHED":
                return
            sid = st["id"]
            if self.api.set_price(sid, best_price):
                with self._state_lock():
                    st["price"] = best_price
                    sold_disp = self.last_est_sold.get(sid, 0)
                    fill_disp = self.world.store_fulfillment_ema.get(sid, 1.0)
                    stock_pct = (100.0 * cur_inv / max(1, shelf_cap))
                    log.info(
                        f"[TICK {cur_tick_snap}] Store '{st['name']}' [{regime_label}]: "
                        f"price={best_price} (p-avg={best_price - zone_avg_disp:+.1f}) | "
                        f"inv={cur_inv}/{shelf_cap} ({stock_pct:.0f}%) | sold~{sold_disp} | "
                        f"fill~{fill_disp:.2f} | rating={rating_val:.3f} | zone_avg_eff~{zone_avg_disp:.1f}"
                    )
            elif getattr(self.api, "last_status", None) == 409:
                with self._state_lock():
                    self.world.phase = "FINISHED"
                return

    def _remove_order_from_plan(self, planned_deliveries: dict[int, dict[int, int]], ord_item):
        s_map = planned_deliveries.get(ord_item.store_id)
        if not s_map:
            return
        for t in range(2, ord_item.duration_ticks + 1):
            abs_t = self.world.tick + t
            if abs_t in s_map:
                s_map[abs_t] = max(0, s_map[abs_t] - ord_item.quantity_per_tick)

    def _collect_contract_deliveries(self, owned: list[dict], horizon: int) -> dict[int, dict[int, int]]:
        cur_tick = self.world.tick
        out: dict[int, dict[int, int]] = {}
        for st in owned:
            sid = st["id"]
            sim_state = self._build_sim_store_state(st)
            s_map: dict[int, int] = {}
            for t in range(1, horizon + 1):
                abs_t = cur_tick + t
                tot = 0
                for c in sim_state.contracts:
                    if c.end_tick < abs_t:
                        continue
                    if c.status == "ACTIVE" or (c.status == "QUEUED" and t >= 2 and c.end_tick > cur_tick + 1):
                        tot += c.qty_per_tick
                s_map[abs_t] = min(sim_state.shelf_capacity, tot)
            out[sid] = s_map
        return out

    def _run_v8_supply_fallback(
        self,
        owned_sorted: list[dict],
        store_demands: dict[int, float],
        total_est_demand: float,
        total_cash_budget: int,
        store_contexts: dict[int, tuple[SimParams, List[SimZone], float]],
        ticks_left: int,
        server_max_dur: int,
        is_scarcity: bool,
        is_abundance: bool,
        cash_survival: bool,
        live_contracts: int,
    ) -> int:
        for st in owned_sorted:
            if live_contracts >= 220:
                break
            sid = st["id"]
            sim_state = self._build_sim_store_state(st)
            store_params, zones, eff_cost = store_contexts[sid]
            cheapest_sup_price = int(round(eff_cost))
            ref_price = self._beam_search_price(
                sim_state, zones, store_params, ticks_left, cash_survival=cash_survival
            )

            demand_share = store_demands[sid] / total_est_demand
            store_budget = min(
                self.world.balance,
                int(round(total_cash_budget * demand_share)) if len(owned_sorted) > 1 else self.world.balance,
            )

            if is_scarcity:
                pref_base_dur = server_max_dur if self.world.balance >= 80_000 else min(server_max_dur, 15)
                pref_peak_dur = min(server_max_dur, 15 if ticks_left > 80 else 5)
            else:
                pref_base_dur = (
                    server_max_dur
                    if self.world.balance >= 200_000
                    else (25 if self.world.balance >= 60_000 else 15)
                )
                pref_peak_dur = 12 if (ticks_left > 80 and self.world.balance >= 40_000) else 5

            base_dur = min(server_max_dur, ticks_left, pref_base_dur)
            peak_dur = min(server_max_dur, ticks_left, pref_peak_dur)

            base_qty, peak_qty = self._compute_base_and_peak_order(
                sim_state, zones, store_params, ref_price, ticks_left, base_dur, peak_dur, cheapest_sup_price
            )
            if base_qty >= 1 and base_dur >= 2:
                spent = self._order_supply(
                    sid,
                    base_qty,
                    base_dur,
                    max_cash=store_budget,
                    is_scarcity=is_scarcity,
                    is_abundance=is_abundance,
                )
                store_budget = max(0, store_budget - spent)
                live_contracts += 1
            if peak_qty >= 1 and peak_dur >= 2 and store_budget > 0 and live_contracts < 200:
                if (
                    self._order_supply(
                        sid,
                        peak_qty,
                        peak_dur,
                        max_cash=store_budget,
                        is_scarcity=is_scarcity,
                        is_abundance=is_abundance,
                    )
                    > 0
                ):
                    live_contracts += 1
        return live_contracts

    def _effective_marginal_cost(self, sid: int) -> float:
        """Real replacement cost: weighted active contract price or cheapest unblocked supplier."""
        base_floor = max(1.0, float(self.world.lowest_supplier_price))
        tot_q, tot_cost = 0, 0.0
        for c in self.world.contracts.values():
            if c.get("storeId") != sid or c.get("status") not in ("ACTIVE", "QUEUED"):
                continue
            q = int(c.get("quantityPerTick", 0) or 0)
            c_price = float(c.get("offeredPrice") or c.get("pricePerUnit") or c.get("unitPrice") or 0)
            dur = max(2, int(c.get("durationTicks") or 10))
            if q > 0 and c_price > 0:
                tot_q += q
                # Amortize 1-tick activation delay directly (no separate *1.10 later)
                tot_cost += q * (c_price * dur / (dur - 1))
        if tot_q > 0:
            return max(base_floor, tot_cost / tot_q)
        sup_list = self.world.suppliers.values() if isinstance(self.world.suppliers, dict) else self.world.suppliers
        avail_prices = [
            float(sup.get("pricePerUnit", base_floor))
            for sup in sup_list
            if (int(sup.get("capacityPerTick", 0)) - int(sup.get("usedCapacity", 0)) - int(sup.get("queuedQuantity", 0))) > 0
        ]
        return max(base_floor, min(avail_prices) * 1.07) if avail_prices else base_floor * 1.07

    def _build_sim_params(self, marginal_cost: float | None = None) -> SimParams:
        return SimParams(
            reservation_price=max(2.0, self.world.reservation_price),
            lowest_supplier_price=max(1.0, marginal_cost if marginal_cost is not None else self.world.lowest_supplier_price),
            demand_per_customer=self.world.demand_per_customer,
            fulfillment_target=self.world.fulfillment_target,
            fulfillment_reward_scale=self.world.fulfillment_reward_scale,
            stockout_penalty_scale=self.world.stockout_penalty_scale,
            rating_delta_scale=self.world.rating_delta_scale,
            rating_floor=self.world.rating_floor,
            rating_ceiling=self.world.rating_ceiling,
            cancel_penalty_percent=self.world.cancel_penalty_percent,
        )

    def _observe_zone_avg_algebraic(self, sid: int, st: dict, zones: List[SimZone], params: SimParams):
        default_avg = max(
            params.lowest_supplier_price + 1.0,
            (params.reservation_price + params.lowest_supplier_price * 1.1) * 0.5,
        )
        # Collect live competitor prices from zone-stats whenever the server provides them.
        live_prices: List[float] = []
        for z in self.world.zones.values():
            if sid not in z.get("storeIds", []):
                continue
            z_stat = self.world.zone_stats.get(z["id"]) or self.world.zone_stats.get(z.get("name")) or {}
            for zs in z_stat.get("stores", []):
                z_sid = zs.get("storeId") or zs.get("id")
                if z_sid == sid or (zs.get("owner") or zs.get("ownerTeam")) is None:
                    continue
                if self.world.rival_status.get(z_sid) in ("empty", "idle"):
                    continue
                p = zs.get("price")
                if p and p > 0:
                    live_prices.append(float(p))

        live_avg: float | None = (sum(live_prices) / len(live_prices)) if live_prices else None

        if not self.world.flags.pricing_closed_loop_rating:
            # Legacy behavior: early return when live prices exist
            if live_avg is not None:
                self.observed_zone_avg[sid] = live_avg
                return

        prev = self.prev_store_obs.get(sid)
        if prev is None:
            init_avg = live_avg if live_avg is not None else default_avg
            self.observed_zone_avg.setdefault(sid, init_avg)
            self.zone_avg_eff.setdefault(sid, init_avg)
            return

        prev_inv, prev_r, prev_p, prev_deliv = prev
        cur_inv = int(st.get("inventory", 0))
        cur_r = float(st.get("rating", 3.0))
        delta_r_obs = cur_r - prev_r
        self.last_delta_rating_obs[sid] = delta_r_obs

        # Task 2.1: Compare predicted_Δrating vs observed_Δrating per tick
        if self.world.flags.pricing_closed_loop_rating and sid in self.last_pred_delta_rating:
            pred_dr = self.last_pred_delta_rating[sid]
            resid = abs(delta_r_obs - pred_dr)
            hist = self.rating_residuals.setdefault(sid, [])
            hist.append(resid)
            if len(hist) > 20:
                del hist[:-20]
            mean_resid = sum(hist) / len(hist)
            self.sim_rating_unreliable[sid] = (len(hist) >= 5 and mean_resid > 0.003)
            log.debug(
                f"[RATING-CHK] Store {sid}: pred_dr={pred_dr:+.4f} vs obs_dr={delta_r_obs:+.4f} "
                f"(mean_resid_20={mean_resid:.4f}, unreliable={self.sim_rating_unreliable[sid]})"
            )

        # Estimate sold units: prefer API unitsSold if available, else avail_prev - cur_inv
        avail_prev = min(int(st.get("shelfCapacity", 500)), prev_inv + max(0, prev_deliv))
        api_sold = self.world.store_last_units_sold.get(sid)
        if api_sold is not None and api_sold >= 0:
            est_sold = int(api_sold)
        else:
            est_sold = max(0, avail_prev - cur_inv)
        self.last_est_sold[sid] = est_sold

        # Estimate willing demand at prev_p & prev_r for fulfillment_adj
        est_willing = 0
        if prev_p > 0 and prev_p < params.reservation_price:
            for z in zones:
                sum_r = z.rival_rating_sum + prev_r
                cus = round(z.population * (prev_r / sum_r)) if sum_r > 0 else 0
                max_d = round(cus * params.demand_per_customer)
                est_willing += max(0, round(max_d * max(0.0, 1.0 - prev_p / params.reservation_price)))
        if est_willing > 0:
            fill_ratio = min(1.0, est_sold / float(est_willing))
        else:
            fill_ratio = 1.0 if cur_inv > 0 else 0.0
        prev_fill = self.world.store_fulfillment_ema.get(sid, fill_ratio)
        self.world.store_fulfillment_ema[sid] = 0.35 * fill_ratio + 0.65 * prev_fill

        alg_avg: float | None = None
        can_invert = (
            prev_p > 0
            and est_sold > 0
            and prev_r > params.rating_floor + 0.01
            and prev_r < params.rating_ceiling - 0.01
            and cur_r > params.rating_floor + 0.001
            and cur_r < params.rating_ceiling - 0.001
            and abs(delta_r_obs) < 0.03
        )
        if can_invert:
            prev_eff = self.zone_avg_eff.get(sid, self.observed_zone_avg.get(sid, default_avg))
            inferred = infer_zone_avg_price(
                prev_rating=prev_r,
                new_rating=cur_r,
                your_price=prev_p,
                willing_demand=max(est_sold, est_willing),
                units_sold=est_sold,
                prev_est_zone_avg=prev_eff,
                fulfillment_target=params.fulfillment_target,
                reward_scale=params.fulfillment_reward_scale,
                penalty_scale=params.stockout_penalty_scale,
                delta_scale=params.rating_delta_scale,
            )
            alg_avg = max(params.lowest_supplier_price + 1.0, min(params.reservation_price * 0.85, inferred))
            # Smooth EMA update on closed-loop effective zone average
            self.zone_avg_eff[sid] = 0.45 * alg_avg + 0.55 * prev_eff

        if self.world.flags.pricing_closed_loop_rating:
            eff_cur = self.zone_avg_eff.get(sid)
            if live_avg is not None and eff_cur is not None:
                diff = live_avg - eff_cur
                combined = 0.65 * eff_cur + 0.35 * live_avg
                self.observed_zone_avg[sid] = combined
                self.zone_avg_eff[sid] = combined
                log.debug(
                    f"[ZONE-AVG] Store {sid}: live={live_avg:.2f}, alg_eff={eff_cur:.2f}, "
                    f"diff={diff:+.2f} -> combined={combined:.2f}"
                )
            elif eff_cur is not None:
                self.observed_zone_avg[sid] = eff_cur
            elif live_avg is not None:
                self.observed_zone_avg[sid] = live_avg
                self.zone_avg_eff[sid] = live_avg
            else:
                self.observed_zone_avg.setdefault(sid, default_avg)
                self.zone_avg_eff.setdefault(sid, default_avg)
        elif alg_avg is not None:
            self.observed_zone_avg[sid] = alg_avg

        final_avg = self.observed_zone_avg.get(sid)
        if final_avg is not None:
            for z in self.world.zones.values():
                if sid in z.get("storeIds", []):
                    self.world.spy_zone_avg[z["id"]] = final_avg

    def _build_sim_zones(self, store_id: int, my_rating: float) -> List[SimZone]:
        res_p = max(2.0, self.world.reservation_price)
        base_rival_price = self.observed_zone_avg.get(store_id) or max(
            self.world.lowest_supplier_price + 1.0,
            (res_p + self.world.lowest_supplier_price * 1.1) * 0.5,
        )

        sim_zones: List[SimZone] = []
        for z in self.world.zones.values():
            if store_id not in z.get("storeIds", []):
                continue
            z_stat = self.world.zone_stats.get(z["id"]) or self.world.zone_stats.get(z.get("name")) or {}
            rival_rating_sum = 0.0
            active_rival_count = 0
            observed_prices: List[float] = []
            for zs in z_stat.get("stores", []):
                z_sid = zs.get("storeId") or zs.get("id")
                if z_sid == store_id or (zs.get("owner") or zs.get("ownerTeam")) is None:
                    continue
                rival_rating_sum += float(zs.get("rating") or 3.0)
                # Global Spy: empty-shelf (delta == -0.04) or idle rivals do not exert price pressure!
                if self.world.rival_status.get(z_sid) in ("empty", "idle"):
                    continue
                active_rival_count += 1
                p = zs.get("price") or self.world.rival_est_price.get(z_sid) or 0
                if p and p > 0:
                    observed_prices.append(float(p))

            if not z_stat:
                for s_id in z.get("storeIds", []):
                    if s_id != store_id and self.world.stores.get(s_id, {}).get("owner"):
                        rival_rating_sum += float(self.world.stores[s_id].get("rating", 3.0))
                        if self.world.rival_status.get(s_id) not in ("empty", "idle"):
                            active_rival_count += 1
                if rival_rating_sum == 0 and len(z.get("storeIds", [])) > 1:
                    est_rivals = len(z["storeIds"]) - 1
                    rival_rating_sum = est_rivals * 3.0 * 0.85
                    active_rival_count = est_rivals

            if active_rival_count == 0:
                rival_avg = 0.0  # No active selling rival in this zone -> no price-comparison penalty!
            else:
                eff_z_avg = self.zone_avg_eff.get(store_id)
                if self.world.flags.pricing_closed_loop_rating and eff_z_avg is not None and eff_z_avg > 0:
                    if observed_prices:
                        live_z = sum(observed_prices) / len(observed_prices)
                        rival_avg = 0.65 * eff_z_avg + 0.35 * live_z
                    else:
                        rival_avg = eff_z_avg
                else:
                    rival_avg = (
                        sum(observed_prices) / len(observed_prices)
                        if observed_prices
                        else self.world.spy_zone_avg.get(z["id"], base_rival_price)
                    )
                rival_avg = max(self.world.lowest_supplier_price + 1.0, min(res_p - 1.0, rival_avg))

            sim_zones.append(
                SimZone(
                    zone_id=z["id"],
                    population=float(z.get("population", 0)),
                    rival_rating_sum=rival_rating_sum,
                    rival_count=active_rival_count,
                    rival_avg_price=rival_avg,
                )
            )
        return sim_zones

    def _build_sim_store_state(self, st: dict) -> SimStoreState:
        sid = st["id"]
        contracts: List[SimContract] = []
        seen_signatures: set[tuple[int, int]] = set()
        for c in self.world.contracts.values():
            if c.get("storeId") != sid:
                continue
            status = c.get("status")
            if status not in ("ACTIVE", "QUEUED"):
                continue
            qty = int(c.get("quantityPerTick", 0))
            end_t = int(c.get("endTick", self.world.tick + 1))
            seen_signatures.add((qty, end_t))
            contracts.append(
                SimContract(
                    qty_per_tick=qty,
                    offered_price=int(c.get("offeredPrice", self.world.lowest_supplier_price)),
                    end_tick=end_t,
                    duration_ticks=int(c.get("durationTicks", 1)),
                    start_tick=c.get("startTick"),
                    status=status,
                )
            )
        for o_sid, o_qty, o_price, o_dur, o_end, _ in self._optimistic_contracts:
            if o_sid == sid and (o_qty, o_end) not in seen_signatures:
                contracts.append(
                    SimContract(
                        qty_per_tick=o_qty,
                        offered_price=o_price,
                        end_tick=o_end,
                        duration_ticks=o_dur,
                        status="QUEUED",
                    )
                )
        return SimStoreState(
            tick=self.world.tick,
            cash=float(self.world.balance),
            inventory=int(st.get("inventory", 0)),
            rating=float(st.get("rating", 3.0)),
            shelf_capacity=int(st.get("shelfCapacity", 200)),
            contracts=contracts,
        )

    def _candidate_prices(
        self,
        state: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        ticks_left: int = 10,
        extra_next_deliv: int = 0,
    ) -> List[int]:
        est_unit_cost = params.lowest_supplier_price
        if ticks_left > 12:
            if state.inventory < state.shelf_capacity * 0.65:
                min_p = max(1, int(math.ceil(est_unit_cost * 1.18)))
            else:
                min_p = max(1, int(math.ceil(est_unit_cost)) + 2)
        else:
            min_p = max(1, int(math.ceil(self.world.lowest_supplier_price)))
        max_p = max(min_p, int(math.floor(params.reservation_price)) - 1)

        next_deliv = sum(
            c.qty_per_tick
            for c in state.contracts
            if c.status == "ACTIVE" and c.end_tick >= state.tick + 1
        ) + max(0, extra_next_deliv)
        proj_inv = min(state.shelf_capacity, state.inventory + next_deliv)

        p_profit = (params.reservation_price + est_unit_cost) * 0.5
        if proj_inv <= 0:
            # Empty-shelf shield: strictly > R so integer R (e.g. 50.0) gets zero demand
            return [max(1, int(math.floor(params.reservation_price)) + 1)]

        max_dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + state.rating
            cus = round(z.population * (state.rating / sum_r)) if sum_r > 0 else 0
            max_dem += round(cus * params.demand_per_customer)
        if max_dem <= 0:
            max_dem = max(60.0, state.shelf_capacity * 0.85)

        p_rev = params.reservation_price * 0.5
        cands = {
            min_p,
            int(round(p_rev * 0.72)),
            int(round(p_rev)),
            int(round(p_rev * 0.90)),
            int(round(p_profit * 0.92)),
            int(round(p_profit * 0.96)),
            int(round(p_profit)),
            int(round(p_profit * 1.05)),
            int(round(p_profit * 1.12)),
            int(round(p_profit * 1.18)),
            int(round(p_profit * 1.24)),
        }
        if max_dem > 0:
            flow_target = (
                proj_inv
                if ticks_left <= 12
                else min(float(proj_inv), max(10.0, state.shelf_capacity * 0.35))
            )
            p_clear = params.reservation_price * max(0.0, 1.0 - (flow_target / max_dem))
            cands.add(int(round(p_clear)))
            cands.add(int(round(p_clear * 0.95)))

        active_rivals = [z.rival_avg_price for z in zones if z.rival_count > 0 and z.rival_avg_price > 0]
        if active_rivals:
            avg_rival = sum(active_rivals) / len(active_rivals)
            cands.add(int(round(avg_rival * 0.88)))
            cands.add(int(round(avg_rival * 0.93)))
            cands.add(int(round(avg_rival * 0.94)))
            cands.add(int(round(avg_rival)))
            cands.add(int(round(avg_rival * 1.07)))
            cands.add(int(round(avg_rival * 1.08)))
            cands.add(int(round(avg_rival * 1.16)))
            cands.add(int(round(avg_rival * 1.24)))
            if self.world.flags.pricing_analytic_rating_value or self.world.flags.pricing_regime_policy:
                # Task 2.3: explicit harvest (p_high) candidate in beam
                p_harvest_cand = max(p_profit, avg_rival * 1.07)
                cands.add(int(round(p_harvest_cand)))
                cands.add(int(round(max(p_profit, avg_rival * 1.08))))

        if max_dem > state.shelf_capacity and state.shelf_capacity > 0:
            # Capacity-bound clearing price candidate
            p_cap_clear = params.reservation_price * max(0.0, 1.0 - (state.shelf_capacity / max_dem))
            cands.add(int(round(p_cap_clear)))

        res_list = sorted({max(min_p, min(max_p, p)) for p in cands})
        # During end-of-game liquidation, include >= R to stop selling if price < min_supplier_price
        if ticks_left <= 12:
            stop_p = max(1, int(math.ceil(params.reservation_price)))
            if stop_p not in res_list:
                res_list.append(stop_p)
        return res_list

    def _compute_base_and_peak_order(
        self,
        state: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        price_now: int,
        ticks_left: int,
        base_dur: int,
        peak_dur: int,
        sup_price: int,
    ) -> tuple[int, int]:
        if ticks_left < 3 or peak_dur < 2:
            return 0, 0

        max_dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + state.rating
            cus = round(z.population * (state.rating / sum_r)) if sum_r > 0 else 0
            max_dem += round(cus * params.demand_per_customer)
        if max_dem <= 0:
            max_dem = max(60.0, state.shelf_capacity * 0.85)

        est_unit_cost = sup_price * base_dur / max(1, base_dur - 1)
        if price_now > est_unit_cost and price_now < params.reservation_price:
            p_plan = price_now
        else:
            p_plan = int(round((params.reservation_price + est_unit_cost) * 0.5))
        base_willing = round(max_dem * max(0.0, 1.0 - (p_plan / params.reservation_price)))

        margin_ratio = (p_plan - est_unit_cost) / max(1.0, est_unit_cost)
        eff_safety = self.world.supply_safety_factor
        if self.world.flags.buy_adaptive_safety_stock:
            # Task 3.x: Reduce safety factor when fulfillment ~1.0 and suppliers have free capacity
            tot_cap = sum(int(s.get("capacityPerTick", 0) or 0) for s in self.world.suppliers)
            tot_free = sum(
                max(0, int(s.get("capacityPerTick", 0) or 0) - int(s.get("usedCapacity", 0) or 0) - int(s.get("queuedQuantity", 0) or 0))
                for s in self.world.suppliers
            )
            free_ratio = (tot_free / tot_cap) if tot_cap > 0 else 0.0
            fill_ok = (
                bool(self.world.store_fulfillment_ema)
                and min(self.world.store_fulfillment_ema.values()) >= 0.96
            )
            if fill_ok and free_ratio >= 0.25:
                eff_safety = min(eff_safety, 1.12)
        buf = 1.0 + 0.22 * min(2.0, max(0.8, margin_ratio))
        buf = min(buf, eff_safety + 0.15)
        if state.inventory == 0:
            buf = max(buf, eff_safety + 0.25)
        elif state.inventory < base_willing * 0.25:
            buf = max(buf, eff_safety + 0.10)
        target_rate = min(state.shelf_capacity, max(10, int(math.ceil(base_willing * buf))))

        next_deliv = sum(
            c.qty_per_tick for c in state.contracts if c.status == "ACTIVE" and c.end_tick >= state.tick + 1
        )
        stock_next = min(state.shelf_capacity, state.inventory + next_deliv)
        leftover = max(0, stock_next - base_willing)

        pipeline_t2 = sum(
            c.qty_per_tick
            for c in state.contracts
            if c.status in ("ACTIVE", "QUEUED") and c.end_tick >= state.tick + 2
        )
        needed = target_rate - pipeline_t2 - max(0, leftover - int(base_willing * 0.20))
        if needed < max(5, int(base_willing * 0.1)):
            return 0, 0

        shelf_fill = 0.99 if state.inventory <= state.shelf_capacity * 0.05 else 0.92
        expected_inv_t2 = leftover + pipeline_t2
        shelf_limit = max(0, int(state.shelf_capacity * shelf_fill) - expected_inv_t2)
        total_qty = min(needed, shelf_limit)
        if ticks_left <= 2 * base_dur:
            future_deliv = sum(
                c.qty_per_tick * max(0, min(c.end_tick, state.tick + ticks_left) - (state.tick + 1))
                for c in state.contracts
                if c.status in ("ACTIVE", "QUEUED") and c.end_tick >= state.tick + 2
            )
            max_sellable = max(0, int(base_willing * max(0, ticks_left - 1) - future_deliv - leftover))
            total_qty = min(total_qty, max_sellable)

        if total_qty <= 0:
            return 0, 0

        base_target = min(total_qty, max(0, int(base_willing * 0.72) - pipeline_t2))
        if base_target >= max(5, int(base_willing * 0.15)) and base_dur > peak_dur:
            peak_target = max(0, total_qty - base_target)
            return base_target, peak_target
        return 0, total_qty

    def _endgame_clearing_price(
        self,
        initial: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        ticks_left: int,
        planned_deliveries: dict[int, int] | None = None,
    ) -> int:
        """Solve exact single clearing price over all remaining <=12 ticks so stock doesn't rot at tick T."""
        delivs: list[int] = []
        for offset in range(1, max(1, ticks_left) + 1):
            t_abs = initial.tick + offset
            active_d = sum(
                c.qty_per_tick
                for c in initial.contracts
                if c.status == "ACTIVE" and c.end_tick >= t_abs
            )
            extra_d = max(0, int(planned_deliveries.get(t_abs, 0)) - active_d) if planned_deliveries else 0
            delivs.append(active_d + extra_d)

        if initial.inventory <= 0 and sum(delivs) <= 0:
            return max(1, int(math.floor(params.reservation_price)) + 1)

        zone_pools: list[int] = []
        for z in zones:
            sum_r = z.rival_rating_sum + initial.rating
            cus = round(z.population * (initial.rating / sum_r)) if sum_r > 0 else 0
            zone_pools.append(max(0, round(cus * params.demand_per_customer)))

        floor_v = float(self.world.lowest_supplier_price)
        min_p = max(1, int(math.ceil(floor_v)))
        max_p = max(min_p, int(math.floor(params.reservation_price)) + 1)

        best_p = max_p
        best_val = -1e18
        for p in range(min_p, max_p + 1):
            if p >= params.reservation_price or params.reservation_price <= 0:
                w = 0
            else:
                frac = max(0.0, 1.0 - (p / params.reservation_price))
                w = sum(max(0, round(pool * frac)) for pool in zone_pools)

            inv = initial.inventory
            rev = 0.0
            for d_in in delivs:
                inv = min(initial.shelf_capacity, inv + d_in)
                sold = min(inv, w)
                inv -= sold
                rev += sold * p
            val = rev + inv * floor_v + 1e-4 * p
            if val > best_val:
                best_val = val
                best_p = p
        return best_p

    def _apply_regime_policy(
        self,
        sid: int,
        st: dict,
        sim_state: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        eff_cost: float,
        ticks_left: int,
        beam_price: int,
        planned_deliveries: dict[int, int] | None = None,
        store_rank_idx: int = 0,
        n_owned: int = 1,
    ) -> tuple[int | None, str]:
        """
        Task 2.2 / 2.5: Per-store regime pricing policy:
          a) Demand-bound & rating < 4.0 & ticks_left > 120 -> INVEST (zone_avg_eff * 0.92..0.95)
          b) Rating >= 4.2 (or <= 120 ticks left) -> HARVEST (max(p_opt, zone_avg_eff * 1.06..1.08));
             if rating drops > 0.002/tick, step down 1-2 units.
          c) Capacity-bound (maxDem(p_opt) > shelfCapacity) -> p = R*(1 - shelf/maxDem), rating value 0.
          d) Last ~12 ticks -> handled by _endgame_clearing_price before calling this.
        """
        res_p = max(2.0, float(params.reservation_price))
        min_p = max(1, int(math.ceil(eff_cost)) + 2)
        max_p = max(min_p, int(math.floor(res_p)) - 1)

        next_deliv = sum(
            c.qty_per_tick
            for c in sim_state.contracts
            if c.status == "ACTIVE" and c.end_tick >= sim_state.tick + 1
        )
        if planned_deliveries:
            next_deliv = max(next_deliv, int(planned_deliveries.get(sim_state.tick + 1, 0)))
        proj_inv = min(sim_state.shelf_capacity, sim_state.inventory + next_deliv)
        if proj_inv <= 0:
            return None, "SHIELD"

        max_dem = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + sim_state.rating
            cus = round(z.population * (sim_state.rating / sum_r)) if sum_r > 0 else 0
            max_dem += round(cus * params.demand_per_customer)

        p_opt = 0.5 * (res_p + eff_cost)
        dem_at_popt = max_dem * max(0.0, 1.0 - p_opt / res_p)
        shelf_cap = max(1, sim_state.shelf_capacity)
        is_cap_bound = dem_at_popt > shelf_cap

        # (c) Capacity-bound: clear shelf at highest price; rating has 0 value
        if is_cap_bound and max_dem > 0:
            p_clear = int(round(res_p * max(0.0, 1.0 - (shelf_cap / max_dem))))
            return max(min_p, min(max_p, p_clear)), "CAP_BOUND"

        zone_avg = self.zone_avg_eff.get(sid) or self.observed_zone_avg.get(sid) or p_opt
        cur_r = float(sim_state.rating)
        stock_frac = sim_state.inventory / float(shelf_cap)
        obs_dr = self.last_delta_rating_obs.get(sid, 0.0)
        old_p = int(st.get("price") or 0)

        # Optional A/B mode between our 2 stores in the same round (Task 2.5)
        force_regime = None
        if self.world.flags.pricing_ab_mode and n_owned >= 2:
            force_regime = "AB_INVEST" if (store_rank_idx % 2 == 0) else "AB_HARVEST"

        # (a) INVEST regime: demand-bound, rating < 4.0, ticks_left > 120
        if force_regime == "AB_INVEST" or (
            force_regime is None and cur_r < 4.0 and ticks_left > 120
        ):
            # If shelf has excess stock (>35%), undercut slightly harder (0.92) to clear & climb;
            # if already climbing >= +0.005/tick, stay near 0.95 to avoid self-undercutting spiral.
            if stock_frac > 0.35:
                mult = 0.92
            elif obs_dr >= 0.005 or stock_frac < 0.20:
                mult = 0.95
            else:
                mult = 0.94
            p_inv = int(round(zone_avg * mult))
            # Never sell below marginal cost + 2 or chase an aggressive rival into near-zero margin
            margin_floor = max(min_p, int(round(eff_cost + 0.25 * max(0.0, res_p - eff_cost))))
            # Never price so low that willing demand exceeds physical shelf capacity (prevents R6 stockout loops!)
            if max_dem > shelf_cap:
                shelf_floor = int(round(res_p * max(0.0, 1.0 - (shelf_cap / max_dem))))
            else:
                shelf_floor = min_p
            p_inv = max(margin_floor, shelf_floor, min(max_p, p_inv))
            p_inv = min(max_p, p_inv)
            # Protect against stockout penalty when projected inventory cannot cover willing demand
            if max_dem > 0:
                willing_inv = max_dem * max(0.0, 1.0 - p_inv / res_p)
                if proj_inv < willing_inv * 0.80:
                    p_safe = int(round(res_p * max(0.0, 1.0 - (proj_inv / (0.80 * max_dem)))))
                    p_inv = max(p_inv, min(max_p, int(round(p_opt)) + 4, p_safe))
            return p_inv, (force_regime or "INVEST")

        # (b) HARVEST regime: rating >= 4.2 or late-midgame (ticks_left <= 120) or A/B harvest
        if force_regime == "AB_HARVEST" or (
            force_regime is None and (cur_r >= 4.2 or ticks_left <= 120)
        ):
            p_harv = int(round(max(p_opt, zone_avg * 1.07)))
            p_harv = max(min_p, min(max_p, p_harv))
            # Closed-loop guard: if rating is dropping > 0.002/tick, step down 1-2 units
            if obs_dr < -0.002 and old_p > 0 and old_p < max_p:
                step_dn = 2 if obs_dr < -0.004 else 1
                p_harv = min(p_harv, max(min_p, old_p - step_dn))
            return p_harv, (force_regime or "HARVEST")

        # Transition band (4.0 <= rating < 4.2, ticks_left > 120):
        # If sim rating is unreliable (residual > 0.003), interpolate smoothly from zone_avg to harvest
        if self.sim_rating_unreliable.get(sid, False):
            t_blend = max(0.0, min(1.0, (cur_r - 4.0) / 0.2))
            p_lo = zone_avg * 0.96
            p_hi = max(p_opt, zone_avg * 1.07)
            p_mid_tr = int(round((1.0 - t_blend) * p_lo + t_blend * p_hi))
            return max(min_p, min(max_p, p_mid_tr)), "TRANSITION_CL"

        return beam_price, "BEAM"

    def _beam_search_price(
        self,
        initial: SimStoreState,
        zones: List[SimZone],
        params: SimParams,
        ticks_left: int,
        cash_survival: bool = False,
        planned_deliveries: dict[int, int] | None = None,
        store_id: int | None = None,
    ) -> int:
        if ticks_left <= 12:
            return self._endgame_clearing_price(
                initial, zones, params, ticks_left, planned_deliveries=planned_deliveries
            )

        horizon = min(self.horizon, max(1, ticks_left))
        is_liquidation = False
        # Task 2.4: Use eff_cost (params.lowest_supplier_price) in mid-game net-worth evaluation
        eval_inv_price = (
            float(params.lowest_supplier_price)
            if self.world.flags.pricing_eff_cost_and_slew
            else float(self.world.lowest_supplier_price)
        )
        eval_params = SimParams(
            reservation_price=params.reservation_price,
            lowest_supplier_price=eval_inv_price,
            demand_per_customer=params.demand_per_customer,
            fulfillment_target=params.fulfillment_target,
            fulfillment_reward_scale=params.fulfillment_reward_scale,
            stockout_penalty_scale=params.stockout_penalty_scale,
            rating_delta_scale=params.rating_delta_scale,
            rating_floor=params.rating_floor,
            rating_ceiling=params.rating_ceiling,
            cancel_penalty_percent=params.cancel_penalty_percent,
        )

        customers_per_rating = 0.0
        max_dem_init = 0.0
        for z in zones:
            sum_r = z.rival_rating_sum + initial.rating
            if sum_r > 0:
                customers_per_rating += z.population * z.rival_rating_sum / (sum_r * sum_r)
                cus = round(z.population * (initial.rating / sum_r))
                max_dem_init += round(cus * params.demand_per_customer)
        p_mid = (params.reservation_price + params.lowest_supplier_price) * 0.5
        is_capacity_bound = (
            max_dem_init * max(0.0, 1.0 - (p_mid / max(1.0, params.reservation_price)))
            > initial.shelf_capacity
        )
        unit_margin = max(
            1.0,
            (p_mid - params.lowest_supplier_price) * max(0.15, 1.0 - (p_mid / max(1.0, params.reservation_price))),
        )
        use_analytic_rv = bool(self.world.flags.pricing_analytic_rating_value)
        sim_unreliable = bool(
            store_id is not None
            and self.world.flags.pricing_closed_loop_rating
            and self.sim_rating_unreliable.get(store_id, False)
        )

        beam: List[Tuple[float, SimStoreState, int | None]] = [(0.0, initial, None)]
        stocked_ratio = initial.inventory / max(1, initial.shelf_capacity)
        extreme_low_stock_scarcity = (
            self.world.supply_demand_ratio() < 0.65 and stocked_ratio < 0.15
        )

        for depth in range(horizon):
            next_beam: List[Tuple[float, SimStoreState, int | None]] = []
            for _, st, fp in beam:
                next_tick = st.tick + 1
                extra_deliv = 0
                if planned_deliveries:
                    contract_deliv = sum(
                        c.qty_per_tick
                        for c in st.contracts
                        if c.status == "ACTIVE" and c.end_tick >= next_tick
                    )
                    extra_deliv = max(0, int(planned_deliveries.get(next_tick, 0)) - contract_deliv)

                prices = self._candidate_prices(
                    st,
                    zones,
                    params,
                    ticks_left=ticks_left - depth,
                    extra_next_deliv=extra_deliv,
                )
                if depth == 0 and len(prices) > 1:
                    coarse: List[Tuple[float, SimStoreState, int]] = []
                    for p in prices:
                        nxt = simulate_store_tick(st, zones, p, params, extra_delivery=extra_deliv)
                        nw = store_net_worth(nxt, eval_params)
                        tv = 0.0
                        if not is_liquidation and not sim_unreliable and p >= params.lowest_supplier_price + 2.0:
                            tv = rating_terminal_value(
                                nxt.rating - initial.rating,
                                customers_per_rating,
                                params.demand_per_customer,
                                unit_margin,
                                ticks_left,
                                horizon=1,
                                cash_survival=cash_survival,
                                current_rating=initial.rating,
                                stocked_ratio=stocked_ratio,
                                extreme_low_stock_scarcity=extreme_low_stock_scarcity,
                                use_analytic=use_analytic_rv,
                                is_capacity_bound=is_capacity_bound,
                            )
                        coarse.append((nw + tv, nxt, p))
                    coarse.sort(key=lambda x: x[0], reverse=True)
                    best_p0 = coarse[0][2]
                    normal_ps = [p for p in prices if p < params.reservation_price]
                    if normal_ps and best_p0 < params.reservation_price:
                        min_p, max_p = normal_ps[0], normal_ps[-1]
                        prices = sorted(
                            set(prices) | set(range(max(min_p, best_p0 - 3), min(max_p, best_p0 + 4)))
                        )

                for p in prices:
                    nxt = simulate_store_tick(st, zones, p, params, extra_delivery=extra_deliv)
                    nw = store_net_worth(nxt, eval_params)
                    tv = 0.0
                    if not is_liquidation and not sim_unreliable and p >= params.lowest_supplier_price + 2.0:
                        tv = rating_terminal_value(
                            nxt.rating - initial.rating,
                            customers_per_rating,
                            params.demand_per_customer,
                            unit_margin,
                            ticks_left,
                            horizon=depth + 1,
                            cash_survival=cash_survival,
                            current_rating=initial.rating,
                            stocked_ratio=stocked_ratio,
                            extreme_low_stock_scarcity=extreme_low_stock_scarcity,
                            use_analytic=use_analytic_rv,
                            is_capacity_bound=is_capacity_bound,
                        )
                    next_beam.append((nw + tv, nxt, p if fp is None else fp))

            next_beam.sort(key=lambda x: x[0], reverse=True)
            beam = next_beam[: self.beam_width]
            if not beam:
                break

        if not beam or beam[0][2] is None:
            return max(1, int(round(params.reservation_price * 0.5)))

        return int(beam[0][2])

    def _order_supply(
        self,
        store_id: int,
        qty: int,
        duration: int,
        max_cash: int | None = None,
        is_scarcity: bool = False,
        is_abundance: bool = False,
    ) -> int:
        remaining_qty = qty
        budget_left = self.world.balance if max_cash is None else min(self.world.balance, max_cash)
        total_spent = 0

        queued_mine: dict[int, int] = {}
        for c in self.world.contracts.values():
            if c.get("status") == "QUEUED" and int(c.get("contractId") or 0) not in self.cancelled_ids:
                sid_sup = c.get("supplierId")
                if sid_sup is not None:
                    queued_mine[int(sid_sup)] = queued_mine.get(int(sid_sup), 0) + int(
                        c.get("quantityPerTick") or c.get("qtyPerTick") or 0
                    )

        candidates = []
        for sup in self.world.suppliers:
            sup_id = sup["id"]
            if self.congested_until.get(sup_id, 0) > self.world.tick:
                continue
            free_cap = (
                sup["capacityPerTick"]
                - sup.get("usedCapacity", 0)
                - sup.get("queuedQuantity", 0)
            )
            if free_cap <= 0:
                continue
            cap_ratio = free_cap / max(1, sup["capacityPerTick"])
            bump = 0
            if self.world.flags.buy_abundance_zero_bump and is_abundance and self.world.tick > 2:
                # Task 3.x: Strictly bump = 0 after tick 2 in abundance (>= 1.25)
                bump = 0
            elif self.world.tick <= 1 and sup["pricePerUnit"] <= self.world.lowest_supplier_price + 1:
                # General queuing principle: at tick 0-1 every team starts with inv=0 and hits
                # the cheapest suppliers simultaneously, so always jump the initial queue.
                bump = 3 if is_scarcity else 2
            elif is_abundance:
                # Abundance: offer strictly pricePerUnit after initial tick 0-1 spike
                bump = 0
            elif is_scarcity:
                # Scarcity: jump the queue decisively (+2/+3) on cheapest suppliers early or when tight
                if sup["pricePerUnit"] <= self.world.lowest_supplier_price + 1:
                    bump = 3 if (self.world.tick <= 2 or cap_ratio < 0.50) else 2
                elif cap_ratio < 0.50:
                    bump = 2
                else:
                    bump = 1
                bump = min(3, max(bump, self.supplier_bump.get(sup_id, 0)))
            else:
                if sup["pricePerUnit"] <= self.world.lowest_supplier_price and cap_ratio < 0.6:
                    bump = 1
                elif cap_ratio < 0.4:
                    bump = 2
                elif cap_ratio < 0.65:
                    bump = 1
                bump = min(3, max(bump, self.supplier_bump.get(sup_id, 0)))

            s_rate = self.stuck_rate.get(sup_id, 0.0)
            if not is_abundance and s_rate > 0.35 and bump < 3:
                bump += 1
            if self.world.flags.buy_abundance_zero_bump and is_abundance and self.world.tick > 2:
                bump = 0
            offer_price = sup["pricePerUnit"] + bump
            mine_q = queued_mine.get(sup_id, 0)
            spread_risk = 1.0 + 0.15 * mine_q / max(1.0, free_cap + mine_q) + 0.20 * s_rate
            candidates.append((offer_price * spread_risk, offer_price, -free_cap, sup, free_cap))

        candidates.sort(key=lambda item: (item[0], item[2]))
        for _, offer_price, _, sup, free_cap in candidates:
            if remaining_qty <= 0 or budget_left <= 0:
                break
            order_qty = min(remaining_qty, free_cap)
            dur = duration
            cost = order_qty * offer_price * dur

            min_dur = 5 if (self.world.playing_ticks - self.world.tick) >= 8 else 2
            min_dur = min(dur, min_dur)
            if cost > budget_left and dur > min_dur:
                dur = max(min_dur, min(dur, int(budget_left // max(1, order_qty * offer_price))))
                cost = order_qty * offer_price * dur
            if cost > budget_left:
                order_qty = int(budget_left // max(1, offer_price * dur))
                cost = order_qty * offer_price * dur

            # Skip contracts whose effective delivered unit cost (dur/(dur-1) * offer_price) exceeds R * 0.90
            eff_deliv_cost = offer_price * dur / max(1, dur - 1)
            if cost <= budget_left and order_qty >= 1 and dur >= 2 and eff_deliv_cost < self.world.reservation_price * 0.90:
                ok, err = self.api.create_contract(sup["id"], store_id, order_qty, offer_price, dur)
                if ok:
                    self.world.balance -= cost
                    budget_left -= cost
                    total_spent += cost
                    sup["usedCapacity"] = sup.get("usedCapacity", 0) + order_qty
                    self._optimistic_contracts.append(
                        (store_id, order_qty, offer_price, dur, self.world.tick + dur, self.world.tick)
                    )
                    remaining_qty -= order_qty
                    log.info(
                        f"[CONTRACT] Store {store_id} <- {order_qty} u/tick x {dur} ticks "
                        f"@ {offer_price} (cost={cost}, cash={self.world.balance})"
                    )
                elif "duration" in err.lower() or "cap" in err.lower() or "limit" in err.lower():
                    self.learned_max_dur = max(2, dur // 2)
                    log.info(f"Adapted max contract duration to {self.learned_max_dur}")
                    break
        return total_spent
